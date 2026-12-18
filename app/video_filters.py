from dataclasses import dataclass

import av
import cv2
import numpy as np

_FACE_CASCADE_PATH = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
_DETECT_SCALE = 0.5
_DETECT_INTERVAL = 2
_MAX_MISSED_DETECTIONS = 3

_OUTER_COLOR = (246, 246, 246)
_OUTLINE_COLOR = (32, 32, 40)
_INNER_COLOR = (184, 150, 255)
_NOSE_COLOR = (170, 140, 255)
_WHISKER_COLOR = (230, 230, 230)


@dataclass
class _Face:
    x: int
    y: int
    w: int
    h: int


class CatEarsFilter:
    """Накладывает кошачьи ушки, носик и усы на найденные лица."""

    def __init__(self) -> None:
        self._cascade = cv2.CascadeClassifier(_FACE_CASCADE_PATH)
        if self._cascade.empty():
            raise RuntimeError(f"Не удалось загрузить каскад лиц: {_FACE_CASCADE_PATH}")
        self._frame_index = 0
        self._last_detect_frame = -100
        self._faces: list[_Face] = []
        self._missed_detections = 0

    def apply(self, frame: av.VideoFrame) -> av.VideoFrame:
        self._frame_index += 1
        bgr = frame.to_ndarray(format="bgr24")
        if self._frame_index - self._last_detect_frame >= _DETECT_INTERVAL:
            self._detect_faces(bgr)
            self._last_detect_frame = self._frame_index
        if not self._faces:
            return frame
        self._draw_mask(bgr)
        out = av.VideoFrame.from_ndarray(bgr, format="bgr24")
        out.pts = frame.pts
        out.time_base = frame.time_base
        return out

    def _detect_faces(self, bgr: np.ndarray) -> None:
        height, width = bgr.shape[:2]
        small = cv2.resize(
            bgr,
            None,
            fx=_DETECT_SCALE,
            fy=_DETECT_SCALE,
            interpolation=cv2.INTER_AREA,
        )
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray = cv2.equalizeHist(gray)
        scale = 1.0 / _DETECT_SCALE
        min_face = max(24, int(min(width, height) * _DETECT_SCALE * 0.12))
        found = self._cascade.detectMultiScale(
            gray,
            scaleFactor=1.1,
            minNeighbors=5,
            minSize=(min_face, min_face),
            flags=cv2.CASCADE_SCALE_IMAGE,
        )
        if len(found) == 0:
            self._missed_detections += 1
            if self._missed_detections >= _MAX_MISSED_DETECTIONS:
                self._faces = []
            return
        self._missed_detections = 0
        self._faces = [
            _Face(int(x * scale), int(y * scale), int(w * scale), int(h * scale))
            for (x, y, w, h) in found
        ]

    def _draw_mask(self, bgr: np.ndarray) -> None:
        height, width = bgr.shape[:2]
        for face in self._faces:
            self._draw_face_mask(bgr, face, width, height)

    @staticmethod
    def _clip(points: list[tuple[float, float]], width: int, height: int) -> np.ndarray:
        return np.array(
            [
                [
                    min(max(int(round(px)), 0), width - 1),
                    min(max(int(round(py)), 0), height - 1),
                ]
                for px, py in points
            ],
            dtype=np.int32,
        )

    def _draw_face_mask(
        self,
        bgr: np.ndarray,
        face: _Face,
        width: int,
        height: int,
    ) -> None:
        cx = face.x + face.w * 0.5
        outline = max(2, int(round(face.w * 0.018)))

        left_outer = self._clip(
            [
                (face.x + 0.06 * face.w, face.y + 0.16 * face.h),
                (face.x + 0.44 * face.w, face.y + 0.02 * face.h),
                (face.x + 0.14 * face.w, face.y - 0.30 * face.h),
            ],
            width,
            height,
        )
        right_outer = self._clip(
            [
                (face.x + 0.56 * face.w, face.y + 0.02 * face.h),
                (face.x + 0.94 * face.w, face.y + 0.16 * face.h),
                (face.x + 0.86 * face.w, face.y - 0.30 * face.h),
            ],
            width,
            height,
        )
        for ear in (left_outer, right_outer):
            cv2.fillConvexPoly(bgr, ear, _OUTER_COLOR, cv2.LINE_AA)
            cv2.polylines(bgr, [ear], True, _OUTLINE_COLOR, outline, cv2.LINE_AA)
            inner = self._inner_triangle(ear)
            cv2.fillConvexPoly(bgr, inner, _INNER_COLOR, cv2.LINE_AA)

        nose_center = (
            int(round(cx)),
            int(round(face.y + 0.62 * face.h)),
        )
        nose_axes = (
            max(4, int(round(face.w * 0.065))),
            max(3, int(round(face.h * 0.04))),
        )
        cv2.ellipse(bgr, nose_center, nose_axes, 0, 0, 360, _NOSE_COLOR, -1, cv2.LINE_AA)
        cv2.ellipse(
            bgr,
            nose_center,
            nose_axes,
            0,
            0,
            360,
            _OUTLINE_COLOR,
            max(1, outline // 2),
            cv2.LINE_AA,
        )

        whisker_thickness = max(1, int(round(face.w * 0.012)))
        nose_y = face.y + 0.62 * face.h
        for side in (-1, 1):
            for offset in (-0.10, 0.0, 0.10):
                start = (
                    int(round(cx + side * 0.10 * face.w)),
                    int(round(nose_y + offset * face.h * 0.4)),
                )
                end = (
                    int(round(cx + side * 0.46 * face.w)),
                    int(round(nose_y + offset * face.h * 1.4)),
                )
                cv2.line(bgr, start, end, _WHISKER_COLOR, whisker_thickness, cv2.LINE_AA)

    @staticmethod
    def _inner_triangle(outer: np.ndarray) -> np.ndarray:
        center = outer.mean(axis=0)
        inner = center + (outer - center) * 0.48
        return inner.astype(np.int32)
