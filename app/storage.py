import os
from datetime import datetime
from pathlib import Path


def transcript_filename(call_started_at: datetime) -> str:
    return call_started_at.strftime("%Y-%m-%d_%H-%M-%S") + ".txt"


def write_transcript(directory: Path, call_started_at: datetime, text: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / transcript_filename(call_started_at)
    tmp = directory / f".{target.name}.tmp"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)
    return target
