import asyncio
import logging
from typing import Callable

import av
import numpy as np
from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError

logger = logging.getLogger(__name__)

TARGET_SAMPLE_RATE = 16000
AUDIO_QUEUE_MAXSIZE = 200
VIDEO_QUEUE_MAXSIZE = 30


class RelayTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self, kind: str = "audio", maxsize: int = AUDIO_QUEUE_MAXSIZE) -> None:
        super().__init__()
        self.kind = kind
        self._queue: asyncio.Queue[av.AudioFrame | av.VideoFrame | None] = asyncio.Queue(
            maxsize=maxsize
        )
        self._stopped = False

    async def recv(self) -> av.AudioFrame | av.VideoFrame:
        frame = await self._queue.get()
        if frame is None:
            raise MediaStreamError
        return frame

    def push(self, frame: av.AudioFrame | av.VideoFrame) -> None:
        if self._stopped:
            return
        try:
            self._queue.put_nowait(frame)
        except asyncio.QueueFull:
            if self.kind == "video":
                try:
                    self._queue.get_nowait()
                    self._queue.put_nowait(frame)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass
            else:
                logger.warning("Очередь ретрансляции переполнена, кадр отброшен")

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        try:
            self._queue.put_nowait(None)
        except asyncio.QueueFull:
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(None)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass


class AudioPeer:
    def __init__(
        self,
        on_frame: Callable[[bytes, av.AudioFrame], None],
        on_video_frame: Callable[[av.VideoFrame], None] | None = None,
    ) -> None:
        self.pc = RTCPeerConnection()
        self.relay = RelayTrack("audio")
        self.video_relay = RelayTrack("video", maxsize=VIDEO_QUEUE_MAXSIZE)
        self._on_frame = on_frame
        self._on_video_frame = on_video_frame
        self._resampler = av.AudioResampler(
            format="s16",
            layout="mono",
            rate=TARGET_SAMPLE_RATE,
        )
        self._track_task: asyncio.Task | None = None
        self._video_task: asyncio.Task | None = None

        @self.pc.on("track")
        def on_track(track: MediaStreamTrack) -> None:
            if track.kind == "audio" and self._track_task is None:
                self._track_task = asyncio.create_task(self._consume(track))
            elif track.kind == "video" and self._video_task is None:
                self._video_task = asyncio.create_task(self._consume_video(track))

    async def _consume(self, track: MediaStreamTrack) -> None:
        try:
            while True:
                try:
                    frame = await track.recv()
                except MediaStreamError:
                    break
                pcm = self._resample(frame)
                if pcm:
                    self._on_frame(pcm, frame)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка чтения входящего аудиотрека")

    async def _consume_video(self, track: MediaStreamTrack) -> None:
        try:
            while True:
                try:
                    frame = await track.recv()
                except MediaStreamError:
                    break
                if self._on_video_frame is not None:
                    self._on_video_frame(frame)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка чтения входящего видеотрека")

    def _resample(self, frame: av.AudioFrame) -> bytes:
        resampled = self._resampler.resample(frame)
        frames = (
            resampled
            if isinstance(resampled, list)
            else ([resampled] if resampled is not None else [])
        )
        parts = []
        for out_frame in frames:
            parts.append(np.asarray(out_frame.to_ndarray(), dtype=np.int16).tobytes())
        return b"".join(parts)

    async def handle_offer(self, sdp: str) -> str:
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
        self.pc.addTrack(self.relay)
        self.pc.addTrack(self.video_relay)
        answer = await self.pc.createAnswer()
        await self.pc.setLocalDescription(answer)
        await _wait_ice_gathering(self.pc)
        return self.pc.localDescription.sdp

    async def close(self) -> None:
        for task in (self._track_task, self._video_task):
            if task is not None:
                task.cancel()
        self._track_task = None
        self._video_task = None
        self.relay.stop()
        self.video_relay.stop()
        await self.pc.close()


async def _wait_ice_gathering(pc: RTCPeerConnection, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while pc.iceGatheringState != "complete":
        if asyncio.get_running_loop().time() >= deadline:
            logger.warning("ICE gathering не завершился за %.1f с", timeout)
            break
        await asyncio.sleep(0.05)
