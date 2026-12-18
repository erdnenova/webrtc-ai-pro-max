import os
from dataclasses import dataclass
from pathlib import Path


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    gigaam_model_type: str = "rnnt"
    gigaam_context_ms: int = 320
    llama_server_url: str = "http://127.0.0.1:8080"
    llama_model: str = "lfm3-1.7b"
    llama_timeout_seconds: float = 180.0
    transcripts_dir: Path = Path("transcripts")
    vad_silence_ms: int = 600
    max_utterance_seconds: float = 20.0
    video_filter: str = "cat"
    host: str = "127.0.0.1"
    port: int = 8000


def load_settings() -> Settings:
    return Settings(
        gigaam_model_type=os.getenv("GIGAAM_MODEL_TYPE", "rnnt"),
        gigaam_context_ms=_int_env("GIGAAM_CONTEXT_MS", 320),
        llama_server_url=os.getenv("LLAMA_SERVER_URL", "http://127.0.0.1:8080").rstrip("/"),
        llama_model=os.getenv("LLAMA_MODEL", "lfm3-1.7b"),
        llama_timeout_seconds=float(os.getenv("LLAMA_TIMEOUT_SECONDS", "180")),
        transcripts_dir=Path(os.getenv("TRANSCRIPTS_DIR", "transcripts")),
        vad_silence_ms=_int_env("VAD_SILENCE_MS", 600),
        max_utterance_seconds=float(os.getenv("MAX_UTTERANCE_SECONDS", "20")),
        video_filter=(
            "none"
            if os.getenv("VIDEO_FILTER", "cat").strip().lower() in {"none", "off", "0"}
            else "cat"
        ),
        host=os.getenv("HOST", "127.0.0.1"),
        port=_int_env("PORT", 8000),
    )
