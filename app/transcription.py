import logging
import queue
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable

import mlx.core as mx
import numpy as np
import webrtcvad
from gigaam_mlx import load_model
from gigaam_mlx.audio import compute_mel

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
FRAME_MS = 30
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 480
FRAME_BYTES = FRAME_SAMPLES * 2  # 960

_GIGAAM_LOCK = threading.Lock()
_GIGAAM_MODEL = None
_GIGAAM_TOKENIZER = None
_GIGAAM_WARMED_FOR: str | None = None
_GIGAAM_MODEL_TYPE: str | None = None

HALLUCINATION_RE = re.compile(
    r"^\s*(?:"
    r"редактор\s+субтитров\b|"
    r"корректор\b|"
    r"субтитры\s+(?:создавал|делал|переводил|подготовил|редактировал)\b|"
    r"продолжение\s+следует\b|"
    r"спасибо\s+за\s+просмотр\b|"
    r"подписывайтесь\s+на\s+канал\b|"
    r"все\s+права\s+защищены\b"
    r")",
    re.IGNORECASE,
)


def is_hallucination(text: str) -> bool:
    return bool(HALLUCINATION_RE.match(text))


@dataclass
class Segment:
    speaker: int
    start: float
    end: float
    text: str
    utterance_id: int = 0


@dataclass
class _Job:
    kind: str
    utterance_id: int
    audio: bytes
    start_time: float
    end_time: float


def _pcm_bytes_to_float(audio: bytes) -> np.ndarray:
    return np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0


def _transcribe_full_locked(model, tokenizer, audio: np.ndarray) -> str:
    if audio.size == 0:
        return ""
    mel = compute_mel(audio)
    if mel.shape[0] == 0:
        return ""
    encoded, seq_len = model.encode(mx.array(mel[np.newaxis]))
    mx.eval(encoded)
    tokens, _frames = model.decode_with_timestamps(encoded, int(seq_len))
    return tokenizer.decode(list(tokens)).strip()


def _ensure_model_locked(model_type: str):
    global _GIGAAM_MODEL, _GIGAAM_TOKENIZER, _GIGAAM_MODEL_TYPE
    if _GIGAAM_MODEL is None or _GIGAAM_MODEL_TYPE != model_type:
        model, tokenizer = load_model(model_type, dtype="float16")
        _GIGAAM_MODEL = model
        _GIGAAM_TOKENIZER = tokenizer
        _GIGAAM_MODEL_TYPE = model_type
    return _GIGAAM_MODEL, _GIGAAM_TOKENIZER


def warm_up_gigaam(model_type: str = "rnnt") -> None:
    global _GIGAAM_WARMED_FOR
    with _GIGAAM_LOCK:
        if _GIGAAM_WARMED_FOR == model_type:
            return
        try:
            t0 = time.perf_counter()
            model, tokenizer = _ensure_model_locked(model_type)
            _transcribe_full_locked(model, tokenizer, np.zeros(SAMPLE_RATE, dtype=np.float32))
            stream = model.create_stream(tokenizer, future_context_ms=320)
            stream.transcribe_partial(np.zeros(5120, dtype=np.float32))
            stream.flush()
            _GIGAAM_WARMED_FOR = model_type
            logger.info(
                "GigaAM-v4 MLX (%s) загружена и прогрета за %.1f с",
                model_type,
                time.perf_counter() - t0,
            )
        except Exception:
            logger.exception("Не удалось загрузить/прогреть GigaAM-v4 MLX")


class StreamingTranscriber:
    def __init__(
        self,
        speaker: int,
        model_type: str,
        stream_context_ms: int,
        vad_silence_ms: int,
        max_utterance_seconds: float,
        on_segments: Callable[[list[Segment]], None],
        on_interim: Callable[[int, str, str, int], None],
    ) -> None:
        self.speaker = speaker
        self._model_type = model_type
        self._stream_context_ms = stream_context_ms
        self._stream_chunk_bytes = stream_context_ms * SAMPLE_RATE // 1000 * 2
        self._vad = webrtcvad.Vad(2)
        self._silence_frames_limit = max(1, vad_silence_ms // FRAME_MS)
        self._max_chunk_frames = max(1, int(max_utterance_seconds * 1000 / FRAME_MS))
        self._min_speech_frames = max(1, 300 // FRAME_MS)
        self._on_segments = on_segments
        self._on_interim = on_interim

        self._pending = bytearray()
        self._total_samples = 0
        self._created_monotonic = time.monotonic()
        self._start_offset_seconds: float | None = None

        self._in_speech = False
        self._utterance = bytearray()
        self._utterance_start_sample = 0
        self._utterance_speech_frames = 0
        self._silence_frames = 0
        self._utterance_counter = 0
        self._open_utterance_id: int | None = None
        self._stream_fed_bytes = 0

        self._segments: list[Segment] = []
        self.ok_chunks = 0
        self.failed_chunks = 0

        self._stream = None
        self._stream_utterance_id: int | None = None
        self._stream_text = ""

        self._queue: queue.Queue[_Job | None] = queue.Queue()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._worker,
            name=f"transcriber-{self.speaker}",
            daemon=True,
        )
        self._thread.start()

    def feed(self, pcm: bytes) -> None:
        if self._start_offset_seconds is None:
            self._start_offset_seconds = time.monotonic() - self._created_monotonic
        self._pending.extend(pcm)
        while len(self._pending) >= FRAME_BYTES:
            frame = bytes(self._pending[:FRAME_BYTES])
            del self._pending[:FRAME_BYTES]
            self._process_frame(frame)

    def _process_frame(self, frame: bytes) -> None:
        frame_start = self._total_samples
        self._total_samples += FRAME_SAMPLES
        is_speech = self._vad.is_speech(frame, SAMPLE_RATE)

        if is_speech:
            if not self._in_speech:
                self._start_utterance(frame_start)
            self._utterance.extend(frame)
            self._utterance_speech_frames += 1
            self._silence_frames = 0
        elif self._in_speech:
            self._utterance.extend(frame)
            self._silence_frames += 1

        if not self._in_speech:
            return

        if self._silence_frames >= self._silence_frames_limit:
            self._finalize_utterance()
            return
        if len(self._utterance) // FRAME_BYTES >= self._max_chunk_frames:
            self._finalize_utterance()
            return

        while (
            self._open_utterance_id is not None
            and len(self._utterance) - self._stream_fed_bytes >= self._stream_chunk_bytes
        ):
            chunk = bytes(
                self._utterance[self._stream_fed_bytes : self._stream_fed_bytes + self._stream_chunk_bytes]
            )
            self._stream_fed_bytes += self._stream_chunk_bytes
            self._queue.put(
                _Job(
                    kind="partial",
                    utterance_id=self._open_utterance_id,
                    audio=chunk,
                    start_time=0.0,
                    end_time=0.0,
                )
            )

    def _start_utterance(self, frame_start_sample: int) -> None:
        self._in_speech = True
        self._utterance = bytearray()
        self._utterance_start_sample = frame_start_sample
        self._utterance_speech_frames = 0
        self._silence_frames = 0
        self._utterance_counter += 1
        self._open_utterance_id = self._utterance_counter
        self._stream_fed_bytes = 0

    def _finalize_utterance(self) -> None:
        utterance_id = self._open_utterance_id
        speech_frames = self._utterance_speech_frames
        audio = bytes(self._utterance)
        start_time = (self._start_offset_seconds or 0.0) + self._utterance_start_sample / SAMPLE_RATE
        end_time = (self._start_offset_seconds or 0.0) + self._total_samples / SAMPLE_RATE
        self._in_speech = False
        self._utterance = bytearray()
        self._utterance_speech_frames = 0
        self._silence_frames = 0
        self._open_utterance_id = None
        self._stream_fed_bytes = 0
        if utterance_id is None or speech_frames < self._min_speech_frames or not audio:
            return
        self._queue.put(
            _Job(
                kind="final",
                utterance_id=utterance_id,
                audio=audio,
                start_time=start_time,
                end_time=end_time,
            )
        )

    def _worker(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                break
            if job.kind == "partial":
                self._handle_partial(job)
            else:
                self._handle_final(job)

    def _handle_partial(self, job: _Job) -> None:
        try:
            if job.utterance_id != self._open_utterance_id:
                return
            warm_up_gigaam(self._model_type)
            model, tokenizer = _GIGAAM_MODEL, _GIGAAM_TOKENIZER
            delta = ""
            with _GIGAAM_LOCK:
                if self._stream is None or self._stream_utterance_id != job.utterance_id:
                    self._stream = model.create_stream(
                        tokenizer,
                        future_context_ms=self._stream_context_ms,
                    )
                    self._stream_utterance_id = job.utterance_id
                    self._stream_text = ""
                delta = self._stream.transcribe_partial(_pcm_bytes_to_float(job.audio))
                if delta:
                    self._stream_text += delta
            if delta and job.utterance_id == self._open_utterance_id:
                text = self._stream_text.strip()
                if text and not is_hallucination(text):
                    self._on_interim(self.speaker, text, "", job.utterance_id)
        except Exception:
            logger.exception("Ошибка interim-транскрибации (участник %s)", self.speaker)

    def _handle_final(self, job: _Job) -> None:
        try:
            warm_up_gigaam(self._model_type)
            audio = _pcm_bytes_to_float(job.audio)
            with _GIGAAM_LOCK:
                model, tokenizer = _GIGAAM_MODEL, _GIGAAM_TOKENIZER
                text = _transcribe_full_locked(model, tokenizer, audio)
                self._stream = None
                self._stream_utterance_id = None
                self._stream_text = ""
        except Exception:
            logger.exception("Ошибка финальной транскрибации (участник %s)", self.speaker)
            self.failed_chunks += 1
            return
        self.ok_chunks += 1
        text = text.strip()
        if not text or is_hallucination(text):
            return
        segment = Segment(
            speaker=self.speaker,
            start=job.start_time,
            end=job.end_time,
            text=text,
            utterance_id=job.utterance_id,
        )
        self._segments.append(segment)
        try:
            self._on_segments([segment])
        except Exception:
            logger.exception("Ошибка обработки финальных сегментов")

    def finish(self) -> list[Segment]:
        if self._in_speech:
            self._finalize_utterance()
        self._open_utterance_id = None
        self._queue.put(None)
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        return list(self._segments)
