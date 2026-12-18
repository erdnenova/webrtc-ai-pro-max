import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import load_settings
from app.rooms import RoomManager
from app.transcription import warm_up_gigaam

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

settings = load_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    threading.Thread(
        target=warm_up_gigaam,
        args=(settings.gigaam_model_type,),
        daemon=True,
        name="gigaam-warmup",
    ).start()
    yield


app = FastAPI(title="WebRTC AI Transcript", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
room_manager = RoomManager(settings)


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.websocket("/ws/{room_name}")
async def ws_endpoint(ws: WebSocket, room_name: str) -> None:
    await ws.accept()
    joined = await room_manager.join(room_name, ws)
    if joined is None:
        await ws.send_json({"type": "room_full"})
        await ws.close()
        return
    room, participant = joined
    try:
        await participant.send(
            {
                "type": "joined",
                "speaker": participant.speaker,
                "filter": participant.video_filter,
            }
        )
        while True:
            message = await ws.receive_json()
            msg_type = message.get("type")
            if msg_type == "offer":
                try:
                    answer_sdp = await room.handle_offer(participant, message["sdp"])
                except Exception as exc:
                    logger.exception("Ошибка обработки offer")
                    await participant.send(
                        {
                            "type": "call_error",
                            "reason": "webrtc_failed",
                            "message": str(exc),
                        }
                    )
                    continue
                await participant.send({"type": "answer", "sdp": answer_sdp})
            elif msg_type == "chat_message":
                text = message.get("text")
                if isinstance(text, str):
                    await room.handle_chat(participant, text)
            elif msg_type == "set_filter":
                filter_name = message.get("filter")
                if isinstance(filter_name, str):
                    room.set_video_filter(participant, filter_name)
            elif msg_type == "hangup":
                break
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("Ошибка WebSocket-соединения")
    finally:
        await room_manager.leave(room, participant)


def main() -> None:
    import uvicorn

    uvicorn.run("app.main:app", host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
