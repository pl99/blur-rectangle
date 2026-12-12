"""Blur regions that follow a moving object: OpenCV tracks each region, ffmpeg encodes the result."""

import os
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass

import cv2
import numpy as np

Rect = tuple[int, int, int, int]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TRACK_MAX_WIDTH = 480  # trackers run on a downscaled copy; full-HD tracking is far too slow


@dataclass
class Region:
    rect: Rect  # position on the frame at `time`
    time: float = 0.0  # second at which `rect` was marked; tracking starts there


class Cancelled(Exception):
    pass


def create_tracker() -> cv2.Tracker:
    # CSRT (opencv-contrib-python) is more accurate; MIL ships with plain opencv-python.
    if hasattr(cv2, "TrackerCSRT_create"):
        return cv2.TrackerCSRT_create()
    return cv2.TrackerMIL_create()


def apply_effect(frame: np.ndarray, rect: Rect, mode: str, strength: int) -> None:
    """Pixelate or blur `rect` of `frame` in place."""
    fh, fw = frame.shape[:2]
    x, y, w, h = rect
    x0, y0 = max(x, 0), max(y, 0)
    x1, y1 = min(x + w, fw), min(y + h, fh)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return
    roi = frame[y0:y1, x0:x1]
    rw, rh = x1 - x0, y1 - y0
    if mode == "pixelate":
        small_w = max(1, min(strength, rw))
        small_h = max(1, round(small_w * rh / rw))
        small = cv2.resize(roi, (small_w, small_h), interpolation=cv2.INTER_AREA)
        roi[:] = cv2.resize(small, (rw, rh), interpolation=cv2.INTER_NEAREST)
    else:
        # Same radius limit as the ffmpeg boxblur path; two passes like boxblur=r:2.
        radius = max(1, min(strength, min(w, h) // 4))
        k = 2 * radius + 1
        roi[:] = cv2.blur(cv2.blur(roi, (k, k)), (k, k))


def render(input_path: str, output_path: str, regions: list[Region], mode: str, strength: int,
           start: float | None = None, end: float | None = None,
           on_progress: Callable[[float], None] | None = None,
           is_cancelled: Callable[[], bool] | None = None) -> None:
    """Track every region from its marked time onward and write the blurred video.

    Before its marked time a region stays where it was drawn. If tracking is lost,
    the region keeps its last known position so the face is never revealed.
    """
    cap = cv2.VideoCapture(input_path)
    if not cap.isOpened():
        raise RuntimeError("OpenCV не смог открыть видео")
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
    ok, frame = cap.read()
    if not ok:
        raise RuntimeError("В видео нет кадров")
    height, width = frame.shape[:2]

    # Raw frames go in through stdin; audio is copied from the original file.
    cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height}", "-r", f"{fps}",
           "-i", "pipe:0", "-i", input_path,
           "-map", "0:v", "-map", "1:a?", "-c:a", "copy", "-pix_fmt", "yuv420p", "-shortest",
           output_path]
    encoder = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                               creationflags=NO_WINDOW)
    # Drain stderr in parallel so a full pipe cannot block ffmpeg.
    errors: list[bytes] = []
    reader = threading.Thread(target=lambda: errors.extend(encoder.stderr), daemon=True)
    reader.start()

    k = min(1.0, TRACK_MAX_WIDTH / width)  # tracking px / video px
    small_size = (max(1, round(width * k)), max(1, round(height * k)))
    boxes = [r.rect for r in regions]
    trackers: list[cv2.Tracker | None] = [None] * len(regions)
    lo = start if start is not None else 0.0
    hi = end if end is not None else float("inf")
    index = 0
    try:
        while ok:
            if is_cancelled and is_cancelled():
                raise Cancelled
            t = index / fps
            small = cv2.resize(frame, small_size, interpolation=cv2.INTER_AREA) if k < 1 else frame
            for i, region in enumerate(regions):
                if trackers[i] is None:
                    # Start on the frame nearest to the time the region was marked.
                    if t >= region.time - 0.5 / fps:
                        trackers[i] = create_tracker()
                        trackers[i].init(small, tuple(max(1, round(v * k)) for v in region.rect))
                else:
                    found, box = trackers[i].update(small)
                    if found:
                        x, y, _, _ = (round(v / k) for v in box)
                        # Keep the drawn size: trackers may shrink the box and expose the edges.
                        boxes[i] = (x, y, region.rect[2], region.rect[3])
            if lo <= t <= hi:
                for box in boxes:
                    apply_effect(frame, box, mode, strength)
            encoder.stdin.write(frame.tobytes())
            index += 1
            if on_progress and total:
                on_progress(min(index / total * 100, 100))
            ok, frame = cap.read()
        encoder.stdin.close()
        code = encoder.wait()
    except (Cancelled, OSError):
        # OSError covers a broken pipe when ffmpeg dies mid-stream.
        encoder.kill()
        encoder.wait()
        reader.join()
        if os.path.exists(output_path):
            os.remove(output_path)
        message = b"".join(errors).decode(errors="replace")
        if message.strip():
            raise RuntimeError(message) from None
        raise
    finally:
        cap.release()
    reader.join()
    if code != 0:
        raise RuntimeError(b"".join(errors).decode(errors="replace"))
