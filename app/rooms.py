import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime

from fastapi import WebSocket

from app.config import Settings
from app.redaction import (
    RedactionError,
    premask_text,
    redact_text,
    redact_transcript,
    render_transcript,
)
from app.storage import write_transcript
from app.transcription import Segment, StreamingTranscriber
from app.video_filters import CatEarsFilter
from app.webrtc import AudioPeer

logger = logging.getLogger(__name__)


@dataclass
class Participant:
    speaker: int
    ws: WebSocket
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    peer: AudioPeer | None = None
    transcriber: StreamingTranscriber | None = None
    video_filter: str = "cat"

    async def send(self, message: dict) -> None:
        async with self.send_lock:
            await self.ws.send_json(message)


class Room:
    def __init__(self, name: str, settings: Settings, manager: "RoomManager") -> None:
        self.name = name
        self.settings = settings
        self.manager = manager
        self.participants: list[Participant] = []
        self.call_active = False
        self.call_started_at: datetime | None = None
        self.ending = False
        self._loop = asyncio.get_running_loop()
        self._live_queue: asyncio.Queue[list[Segment] | None] = asyncio.Queue()
        self._live_task: asyncio.Task | None = None
        self._cat_filters: dict[int, CatEarsFilter] = {}
        self._cat_filter_failed = False
        self._cat_filter_error_logged = False

    def next_speaker(self) -> int | None:
        used = {p.speaker for p in self.participants}
        for candidate in (1, 2):
            if candidate not in used:
                return candidate
        return None

    def other(self, participant: Participant) -> Participant | None:
        for p in self.participants:
            if p is not participant:
                return p
        return None

    async def broadcast(self, message: dict) -> None:
        for p in list(self.participants):
            try:
                await p.send(message)
            except Exception:
                pass

    def _on_segments_threadsafe(self, segments: list[Segment]) -> None:
        self._loop.call_soon_threadsafe(self._enqueue_live_segments, segments)

    def _on_interim_threadsafe(
        self,
        speaker: int,
        committed: str,
        tail: str,
        utterance_id: int,
    ) -> None:
        self._loop.call_soon_threadsafe(
            self._schedule_interim,
            speaker,
            committed,
            tail,
            utterance_id,
        )

    def _schedule_interim(
        self,
        speaker: int,
        committed: str,
        tail: str,
        utterance_id: int,
    ) -> None:
        if self.call_active and not self.ending:
            asyncio.create_task(
                self._broadcast_interim(speaker, committed, tail, utterance_id)
            )

    async def _broadcast_interim(
        self,
        speaker: int,
        committed: str,
        tail: str,
        utterance_id: int,
    ) -> None:
        if not self.call_active or self.ending:
            return
        await self.broadcast(
            {
                "type": "transcript_interim",
                "speaker": speaker,
                "committed": premask_text(committed),
                "tail": premask_text(tail),
                "utterance_id": utterance_id,
            }
        )

    def _enqueue_live_segments(self, segments: list[Segment]) -> None:
        if self.call_active and not self.ending:
            self._live_queue.put_nowait(segments)

    async def _live_redaction_loop(self) -> None:
        while True:
            segments = await self._live_queue.get()
            if segments is None:
                return
            for seg in segments:
                text = await self._redact_live_segment(seg.text)
                await self.broadcast(
                    {
                        "type": "transcript_segment",
                        "speaker": seg.speaker,
                        "start": seg.start,
                        "end": seg.end,
                        "text": text,
                        "utterance_id": seg.utterance_id,
                    }
                )

    async def _redact_live_segment(self, text: str) -> str:
        try:
            return await redact_text(text, self.settings)
        except RedactionError as exc:
            logger.warning("Не удалось отредактировать live-сегмент: %s", exc)
        except Exception:
            logger.exception("Ошибка live-редакции сегмента")
        return "[текст скрыт: редакция ПДн недоступна]"

    async def _stop_live_redaction(self) -> None:
        task = self._live_task
        self._live_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def start_call(self) -> None:
        if self.call_active or len(self.participants) < 2:
            return
        self.call_active = True
        self.call_started_at = datetime.now()
        self._live_task = asyncio.create_task(self._live_redaction_loop())
        for p in self.participants:
            p.transcriber = StreamingTranscriber(
                speaker=p.speaker,
                model_type=self.settings.gigaam_model_type,
                stream_context_ms=self.settings.gigaam_context_ms,
                vad_silence_ms=self.settings.vad_silence_ms,
                max_utterance_seconds=self.settings.max_utterance_seconds,
                on_segments=self._on_segments_threadsafe,
                on_interim=self._on_interim_threadsafe,
            )
            p.transcriber.start()

    def _handle_frame(self, participant: Participant, pcm: bytes, frame) -> None:
        if not self.call_active or participant.transcriber is None:
            return
        participant.transcriber.feed(pcm)
        other = self.other(participant)
        if other is not None and other.peer is not None:
            other.peer.relay.push(frame)

    def set_video_filter(self, participant: Participant, filter_name: str) -> None:
        if filter_name not in {"cat", "none"}:
            return
        participant.video_filter = filter_name
        if filter_name == "none":
            self._cat_filters.pop(participant.speaker, None)

    def _apply_video_filter(
        self,
        participant: Participant,
        frame,
    ):
        if participant.video_filter != "cat" or self._cat_filter_failed:
            return frame
        cat_filter = self._cat_filters.get(participant.speaker)
        if cat_filter is None:
            try:
                cat_filter = CatEarsFilter()
            except Exception:
                self._cat_filter_failed = True
                logger.exception("Не удалось включить фильтр кошачьих ушек")
                return frame
            self._cat_filters[participant.speaker] = cat_filter
        try:
            return cat_filter.apply(frame)
        except Exception:
            if not self._cat_filter_error_logged:
                self._cat_filter_error_logged = True
                logger.exception("Ошибка применения фильтра кошачьих ушек")
            return frame

    def _handle_video_frame(self, participant: Participant, frame) -> None:
        if not self.call_active:
            return
        other = self.other(participant)
        if other is not None and other.peer is not None:
            other.peer.video_relay.push(self._apply_video_filter(participant, frame))

    async def handle_offer(self, participant: Participant, sdp: str) -> str:
        if self.ending:
            raise RuntimeError("Комната уже закрыта")
        if participant.peer is None:
            participant.peer = AudioPeer(
                on_frame=lambda pcm, frame, p=participant: self._handle_frame(p, pcm, frame),
                on_video_frame=lambda frame, p=participant: self._handle_video_frame(p, frame),
            )
        return await participant.peer.handle_offer(sdp)

    async def handle_chat(self, participant: Participant, text: str) -> None:
        cleaned = text.strip()[:2000]
        if not cleaned:
            return
        await self.broadcast(
            {
                "type": "chat_message",
                "speaker": participant.speaker,
                "text": cleaned,
            }
        )

    async def _close_peers(self) -> None:
        for p in list(self.participants):
            if p.peer is not None:
                try:
                    await p.peer.close()
                except Exception:
                    logger.exception("Ошибка закрытия WebRTC-соединения")

    async def end_call(self) -> None:
        if self.ending:
            return
        self.ending = True
        if not self.call_active:
            await self._close_peers()
            return
        self.call_active = False
        await self._close_peers()
        await self._stop_live_redaction()

        segments: list[Segment] = []
        ok_chunks = 0
        failed_chunks = 0
        for p in self.participants:
            if p.transcriber is None:
                continue
            own = await asyncio.to_thread(p.transcriber.finish)
            segments.extend(own)
            ok_chunks += p.transcriber.ok_chunks
            failed_chunks += p.transcriber.failed_chunks
        segments.sort(key=lambda s: s.start)

        if not segments:
            if failed_chunks > 0 and ok_chunks == 0:
                await self.broadcast(
                    {
                        "type": "call_error",
                        "reason": "transcription_failed",
                        "message": "Не удалось распознать ни одного фрагмента",
                    }
                )
            else:
                await self.broadcast({"type": "no_speech"})
            return

        transcript = render_transcript(segments)
        await self.broadcast({"type": "call_processing"})
        try:
            redacted = await redact_transcript(transcript, self.settings)
        except RedactionError as exc:
            await self.broadcast(
                {
                    "type": "call_error",
                    "reason": "redaction_failed",
                    "message": str(exc),
                }
            )
            return

        if self.call_started_at is None:
            await self.broadcast(
                {
                    "type": "call_error",
                    "reason": "save_failed",
                    "message": "Неизвестно время начала звонка",
                }
            )
            return

        try:
            path = write_transcript(self.settings.transcripts_dir, self.call_started_at, redacted)
        except OSError as exc:
            logger.exception("Не удалось сохранить транскрипт")
            await self.broadcast(
                {
                    "type": "call_error",
                    "reason": "save_failed",
                    "message": str(exc),
                }
            )
            return
        await self.broadcast({"type": "call_saved", "path": str(path)})


class RoomManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.rooms: dict[str, Room] = {}

    async def join(self, room_name: str, ws: WebSocket) -> tuple[Room, Participant] | None:
        room = self.rooms.get(room_name)
        if room is None:
            room = Room(room_name, self.settings, self)
            self.rooms[room_name] = room
        if room.ending:
            return None
        speaker = room.next_speaker()
        if speaker is None:
            return None
        participant = Participant(
            speaker=speaker,
            ws=ws,
            video_filter=self.settings.video_filter,
        )
        room.participants.append(participant)
        if len(room.participants) == 2:
            try:
                other = room.other(participant)
                if other is not None:
                    await other.send({"type": "peer_joined", "speaker": participant.speaker})
                await room.start_call()
            except Exception:
                logger.exception("Не удалось начать звонок в комнате %s", room_name)
                await self.leave(room, participant)
                return None
            if room.ending:
                return None
        return room, participant

    async def leave(self, room: Room, participant: Participant) -> None:
        if room.ending:
            return
        await room.end_call()
        self.rooms.pop(room.name, None)
        for p in list(room.participants):
            if p is not participant:
                try:
                    await p.ws.close()
                except Exception:
                    pass
        room.participants.clear()
