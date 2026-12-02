from __future__ import annotations

import ctypes
import gc
import io
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Cap OpenMP/BLAS thread pools before numpy/torch/cv2 import to prevent
# per-thread arena RSS bloat inside multi-core Linux containers (e.g. Render 512 MB),
# and disable runtime pip auto-installs by Ultralytics on invalid image inputs.
for _thread_env in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_thread_env, "1")
os.environ.setdefault("ULTRALYTICS_SKIP_REQUIREMENTS_CHECKS", "1")
os.environ.setdefault("YOLO_AUTOINSTALL", "false")

logger = logging.getLogger("gatheriq.cv")

MAX_INFERENCE_DIM = 640
DEFAULT_CONF_THRESHOLD = 0.35
CROWD_CONF_THRESHOLD = float(os.getenv("GATHERIQ_CROWD_CONF_THRESHOLD", "0.25"))
CROWD_IOU_THRESHOLD = float(os.getenv("GATHERIQ_CROWD_IOU_THRESHOLD", "0.45"))
CROWD_TILE_MIN_DIM = int(os.getenv("GATHERIQ_CROWD_TILE_MIN_DIM", "1000"))
YUNET_MODEL_NAME = os.getenv("GATHERIQ_YUNET_MODEL", "face_detection_yunet_2023mar.onnx")
YUNET_CONF_THRESHOLD = float(os.getenv("GATHERIQ_YUNET_CONF_THRESHOLD", "0.61"))
EXCLUSIVE_MODELS = os.getenv("GATHERIQ_EXCLUSIVE_MODELS", "true").strip().lower() not in {"0", "false", "no"}
DEFAULT_CROWD_IDLE_TIMEOUT_S = float(os.getenv("GATHERIQ_CROWD_IDLE_TIMEOUT_S", "60"))
MAX_IMAGE_DIMENSION = int(os.getenv("GATHERIQ_MAX_IMAGE_DIM", "8192"))
MAX_IMAGE_PIXELS = int(os.getenv("GATHERIQ_MAX_IMAGE_PIXELS", "40000000"))
MEMORY_PAUSE_THRESHOLD_MB = float(os.getenv("GATHERIQ_MEMORY_PAUSE_THRESHOLD_MB", "475"))


def get_process_rss_mb() -> float:
    """Measure actual current backend process Resident Set Size (RSS) in MiB."""
    try:
        import psutil

        return round(psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024), 1)
    except Exception:
        try:
            with open("/proc/self/status", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        kb = float(line.split()[1])
                        return round(kb / 1024.0, 1)
        except Exception:
            pass
    return 0.0


@dataclass
class StillImageDetectionResult:
    count: int
    count_source: str  # "ai" or "unavailable"
    is_genuine_ai: bool
    confidence: float = 0.0
    boxes: list[dict[str, Any]] = field(default_factory=list)
    annotated_image: str = ""
    frame_width: int = 0
    frame_height: int = 0
    latency_ms: float = 0.0
    message: str = ""
    mode: str = "standard"
    rss_mb: float = 0.0
    memory_threshold_mb: float = MEMORY_PAUSE_THRESHOLD_MB
    memory_pressure: bool = False


@dataclass
class DetectionResult:
    total_count: int
    count_source: str  # "ai", "manual", "unavailable"
    is_genuine_ai: bool
    confidence: float = 0.0
    active_in_frame: int = 0
    ai_unique_count: int = 0
    manual_adjustment: int = 0
    active_track_ids: list[int] = field(default_factory=list)
    boxes: list[dict[str, Any]] = field(default_factory=list)
    frame_width: int = 0
    frame_height: int = 0
    latency_ms: float = 0.0
    message: str = ""
    mode: str = "standard"


class AttendanceCounter:
    """
    Dedicated attendance counting layer that consumes ByteTrack track IDs.

    - Counts each continuously tracked person ID once per session.
    - Keeps AI unique tracked count separate from manual adjustments.
    - Preserves totals across pause/resume cycles.
    - Does not use gender, age, facial recognition, or biometric identity.
    """

    def __init__(self, *, min_hits: int = 1, initial_manual_adjustment: int = 0) -> None:
        self.min_hits = max(1, min_hits)
        self.counted_ids: set[int] = set()
        self.hit_counts: dict[int, int] = {}
        self.manual_adjustment: int = initial_manual_adjustment

    @property
    def ai_unique_count(self) -> int:
        return len(self.counted_ids)

    @property
    def total_count(self) -> int:
        return max(0, self.ai_unique_count + self.manual_adjustment)

    def update(self, track_ids: list[int]) -> int:
        """Register active track IDs for the current frame and return updated total_count."""
        for tid in track_ids:
            if tid < 0:
                continue
            hits = self.hit_counts.get(tid, 0) + 1
            self.hit_counts[tid] = hits
            if hits >= self.min_hits:
                self.counted_ids.add(tid)
        return self.total_count

    def adjust_manual(self, delta: int) -> int:
        """Apply a manual adjustment without corrupting AI unique tracked IDs."""
        new_total = max(0, self.total_count + delta)
        self.manual_adjustment = new_total - self.ai_unique_count
        return self.total_count

    def reset(self) -> None:
        self.counted_ids.clear()
        self.hit_counts.clear()
        self.manual_adjustment = 0


def _build_bytetrack_args() -> Any:
    from ultralytics.utils import IterableSimpleNamespace

    return IterableSimpleNamespace(
        tracker_type="bytetrack",
        track_high_thresh=0.45,
        track_low_thresh=0.15,
        new_track_thresh=0.5,
        track_buffer=30,
        match_thresh=0.8,
        fuse_score=True,
        gmc_method="sparseOptFlow",
        frame_rate=2,
    )


def _resize_for_inference(img: Any, cv2_mod: Any, max_dim: int = MAX_INFERENCE_DIM) -> Any:
    h, w = img.shape[:2]
    if max(h, w) <= max_dim:
        return img
    scale = max_dim / float(max(h, w))
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    return cv2_mod.resize(img, (new_w, new_h), interpolation=cv2_mod.INTER_AREA)


def _inspect_image_header(frame_bytes: bytes) -> tuple[str | None, int, int]:
    """Read image format and dimensions from header without decoding full pixels."""
    is_known_image = (
        frame_bytes.startswith(b"\xff\xd8")
        or frame_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        or (len(frame_bytes) >= 12 and frame_bytes[:4] == b"RIFF" and frame_bytes[8:12] == b"WEBP")
        or frame_bytes.startswith(b"BM")
    )
    if not is_known_image:
        return None, 0, 0
    try:
        from PIL import Image

        with Image.open(io.BytesIO(frame_bytes)) as pil_im:
            w, h = pil_im.size
            fmt = (pil_im.format or "").upper()
        if w <= 0 or h <= 0:
            raise ValueError("Invalid image dimensions.")
        if max(w, h) > MAX_IMAGE_DIMENSION or (w * h) > MAX_IMAGE_PIXELS:
            raise ValueError(
                f"Image dimensions ({w}x{h}) exceed maximum allowed size "
                f"({MAX_IMAGE_DIMENSION}px max side / {MAX_IMAGE_PIXELS // 1_000_000}MP)."
            )
        return fmt, w, h
    except ValueError:
        raise
    except Exception:
        return None, 0, 0


def _select_jpeg_decode_flag(frame_bytes: bytes, cv2_mod: Any, fmt: str | None, width: int, height: int) -> int:
    """Use OpenCV DCT downscaling on oversized JPEGs to avoid multi-megapixel bitmap spikes."""
    flag = cv2_mod.IMREAD_COLOR
    is_jpeg = fmt == "JPEG" or (len(frame_bytes) >= 2 and frame_bytes[:2] == b"\xff\xd8")
    if not is_jpeg:
        return flag
    max_side = max(width, height)
    if max_side >= 3200:
        return getattr(cv2_mod, "IMREAD_REDUCED_COLOR_4", flag)
    if max_side >= 1600:
        return getattr(cv2_mod, "IMREAD_REDUCED_COLOR_2", flag)
    return flag


def _decode_raw_image(frame_bytes: bytes, cv2_mod: Any, np_mod: Any) -> Any:
    """Validate header dimensions and decode with JPEG DCT downscaling for oversized photos."""
    fmt, width, height = _inspect_image_header(frame_bytes)
    decode_flag = _select_jpeg_decode_flag(frame_bytes, cv2_mod, fmt, width, height)
    nparr = np_mod.frombuffer(frame_bytes, np_mod.uint8)
    img = cv2_mod.imdecode(nparr, decode_flag)
    del nparr
    return img


def _decode_and_resize_image(frame_bytes: bytes, cv2_mod: Any, np_mod: Any) -> Any:
    """Validate header dimensions, decode with minimal transient RAM, and resize to <= MAX_INFERENCE_DIM."""
    img = _decode_raw_image(frame_bytes, cv2_mod, np_mod)
    if img is None:
        return None
    resized = _resize_for_inference(img, cv2_mod)
    if resized is not img:
        del img
    return resized


def _merge_tiled_boxes(
    boxes: list[tuple[float, float, float, float, float]],
    iou_thresh: float = 0.45,
    iomin_thresh: float = 0.65,
) -> list[tuple[float, float, float, float, float]]:
    """Deduplicate detections across global + overlapping sequential tiles."""
    if not boxes:
        return []
    kept: list[tuple[float, float, float, float, float]] = []
    for cand in sorted(boxes, key=lambda b: b[4], reverse=True):
        cx1, cy1, cx2, cy2, _ = cand
        ca = max(1e-9, (cx2 - cx1) * (cy2 - cy1))
        duplicate = False
        for kx1, ky1, kx2, ky2, _ in kept:
            inter = max(0.0, min(cx2, kx2) - max(cx1, kx1)) * max(0.0, min(cy2, ky2) - max(cy1, ky1))
            if inter <= 0.0:
                continue
            ka = max(1e-9, (kx2 - kx1) * (ky2 - ky1))
            if (inter / (ca + ka - inter)) >= iou_thresh or (inter / min(ca, ka)) >= iomin_thresh:
                duplicate = True
                break
        if not duplicate:
            kept.append(cand)
    return kept


def _fuse_head_and_yunet_boxes(
    head_boxes: list[tuple[float, float, float, float, float]],
    yunet_boxes: list[tuple[float, float, float, float, float]],
    iou_thresh: float = 0.30,
    iomin_thresh: float = 0.45,
) -> list[tuple[float, float, float, float, float]]:
    """
    Merge primary head detections with partial/overlapping face detections without
    duplicating the same head while preserving distinct overlapping rear heads.
    """
    kept = list(head_boxes)
    if not yunet_boxes:
        return kept

    deduped_yunet = _merge_tiled_boxes(yunet_boxes, iou_thresh=0.35, iomin_thresh=0.55)
    for yx1, yy1, yx2, yy2, yconf in deduped_yunet:
        ya = max(1e-9, (yx2 - yx1) * (yy2 - yy1))
        ycx, ycy = (yx1 + yx2) * 0.5, (yy1 + yy2) * 0.5
        duplicate = False
        subsumed: list[int] = []
        for idx, (hx1, hy1, hx2, hy2, hconf) in enumerate(kept):
            inter = max(0.0, min(yx2, hx2) - max(yx1, hx1)) * max(0.0, min(yy2, hy2) - max(yy1, hy1))
            if inter <= 0.0:
                continue
            ha = max(1e-9, (hx2 - hx1) * (hy2 - hy1))
            iou = inter / max(1e-9, ya + ha - inter)
            iomin = inter / min(ya, ha)
            hcx, hcy = (hx1 + hx2) * 0.5, (hy1 + hy2) * 0.5
            y_in_h = hx1 <= ycx <= hx2 and hy1 <= ycy <= hy2
            h_in_y = yx1 <= hcx <= yx2 and yy1 <= hcy <= yy2

            # High-confidence full-face detection subsumes small lower-confidence facial fragments inside it
            if yconf >= 0.70 and h_in_y and ha < 0.40 * ya and hconf < yconf and (inter / ha) >= 0.65:
                subsumed.append(idx)
                continue

            if iou >= iou_thresh or ((y_in_h or (h_in_y and ha >= 0.40 * ya)) and iomin >= iomin_thresh):
                duplicate = True
                break
        if not duplicate:
            if subsumed:
                sub_set = set(subsumed)
                kept = [b for idx, b in enumerate(kept) if idx not in sub_set]
            kept.append((yx1, yy1, yx2, yy2, yconf))
    return kept


def _reclaim_memory() -> None:
    """Run garbage collection and return freed heap pages to the OS on Linux."""
    gc.collect()
    if sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass


def _normalize_mode(mode: str | None) -> str:
    return "crowd" if mode == "crowd" else "standard"


class SessionVisionTracker:
    """
    Per-session isolated YOLOv8 + ByteTrack + AttendanceCounter processor.
    Ensures different churches and concurrent sessions never share tracker state.
    """

    def __init__(
        self,
        pipeline: VisionPipeline,
        *,
        min_hits: int = 1,
        initial_manual_adjustment: int = 0,
        mode: str = "standard",
    ) -> None:
        self.pipeline = pipeline
        self.mode = _normalize_mode(mode)
        self.counter = AttendanceCounter(
            min_hits=min_hits,
            initial_manual_adjustment=initial_manual_adjustment,
        )
        self._tracker: Any = None
        if self.pipeline.is_ready:
            try:
                from ultralytics.trackers.byte_tracker import BYTETracker

                self._tracker = BYTETracker(_build_bytetrack_args())
            except Exception as exc:
                logger.warning("Failed to initialize per-session ByteTrack: %s", exc)
                self._tracker = None

    def set_mode(self, mode: str | None) -> str:
        """Switch live detection mode between 'standard' and 'crowd'."""
        self.mode = _normalize_mode(mode)
        return self.mode

    def reset(self) -> None:
        self.counter.reset()
        if self.pipeline.is_ready:
            try:
                from ultralytics.trackers.byte_tracker import BYTETracker

                self._tracker = BYTETracker(_build_bytetrack_args())
            except Exception as exc:
                logger.warning("Failed to reset ByteTrack: %s", exc)
                self._tracker = None

    def process_frame(self, frame_bytes: bytes) -> DetectionResult:
        t0 = time.perf_counter()

        if not self.pipeline.is_ready:
            return DetectionResult(
                total_count=self.counter.total_count,
                ai_unique_count=self.counter.ai_unique_count,
                manual_adjustment=self.counter.manual_adjustment,
                count_source="unavailable",
                is_genuine_ai=False,
                message=self.pipeline.status_message,
            )

        if not frame_bytes:
            return DetectionResult(
                total_count=self.counter.total_count,
                ai_unique_count=self.counter.ai_unique_count,
                manual_adjustment=self.counter.manual_adjustment,
                count_source="unavailable",
                is_genuine_ai=False,
                message="Empty image frame received.",
            )

        try:
            import cv2
            import numpy as np

            img = _decode_and_resize_image(frame_bytes, cv2, np)
            del frame_bytes
            if img is None:
                return DetectionResult(
                    total_count=self.counter.total_count,
                    ai_unique_count=self.counter.ai_unique_count,
                    manual_adjustment=self.counter.manual_adjustment,
                    count_source="unavailable",
                    is_genuine_ai=False,
                    message="Invalid or corrupted image frame.",
                )

            frame_h, frame_w = img.shape[:2]
            use_crowd = self.mode == "crowd"

            if use_crowd:
                if self.pipeline._get_crowd_model() is None:
                    return DetectionResult(
                        total_count=self.counter.total_count,
                        ai_unique_count=self.counter.ai_unique_count,
                        manual_adjustment=self.counter.manual_adjustment,
                        count_source="unavailable",
                        is_genuine_ai=False,
                        mode=self.mode,
                        message=self.pipeline.crowd_model_error or "Dense crowd AI model is unavailable.",
                    )
                boxes_np = self.pipeline.detect_crowd_heads(img)
            else:
                boxes_np = self.pipeline.detect_persons(img)
            active_track_ids: list[int] = []
            confidences: list[float] = []
            out_boxes: list[dict[str, Any]] = []

            if boxes_np is not None and len(boxes_np) > 0:
                if self._tracker is not None:
                    tracks = self._tracker.update(boxes_np, img=img)
                    if tracks is not None and len(tracks) > 0:
                        for row in tracks:
                            x1, y1, x2, y2, tid, score = (
                                float(row[0]),
                                float(row[1]),
                                float(row[2]),
                                float(row[3]),
                                int(row[4]),
                                float(row[5]),
                            )
                            active_track_ids.append(tid)
                            confidences.append(score)
                            out_boxes.append({
                                "x1": round(max(0.0, min(1.0, x1 / frame_w)), 4),
                                "y1": round(max(0.0, min(1.0, y1 / frame_h)), 4),
                                "x2": round(max(0.0, min(1.0, x2 / frame_w)), 4),
                                "y2": round(max(0.0, min(1.0, y2 / frame_h)), 4),
                                "track_id": tid,
                                "confidence": round(score, 2),
                            })
                else:
                    # If ByteTrack failed to initialize, report detections without fabricating IDs
                    for i in range(len(boxes_np)):
                        xyxy = boxes_np.xyxy[i]
                        score = float(boxes_np.conf[i])
                        confidences.append(score)
                        out_boxes.append({
                            "x1": round(max(0.0, min(1.0, float(xyxy[0]) / frame_w)), 4),
                            "y1": round(max(0.0, min(1.0, float(xyxy[1]) / frame_h)), 4),
                            "x2": round(max(0.0, min(1.0, float(xyxy[2]) / frame_w)), 4),
                            "y2": round(max(0.0, min(1.0, float(xyxy[3]) / frame_h)), 4),
                            "track_id": None,
                            "confidence": round(score, 2),
                        })

            total_count = self.counter.update(active_track_ids)
            active_in_frame = len(out_boxes)
            avg_conf = sum(confidences) / len(confidences) if confidences else 0.0
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)

            logger.debug(
                "CV frame=%dx%d detections=%d active_ids=%s ai_unique=%d total=%d latency=%.1fms",
                frame_w,
                frame_h,
                active_in_frame,
                active_track_ids,
                self.counter.ai_unique_count,
                total_count,
                latency_ms,
            )

            return DetectionResult(
                total_count=total_count,
                ai_unique_count=self.counter.ai_unique_count,
                manual_adjustment=self.counter.manual_adjustment,
                count_source="ai",
                is_genuine_ai=True,
                confidence=round(avg_conf, 2),
                active_in_frame=active_in_frame,
                active_track_ids=active_track_ids,
                boxes=out_boxes,
                frame_width=frame_w,
                frame_height=frame_h,
                latency_ms=latency_ms,
                mode=self.mode,
                message="Dense Crowd AI (YOLOv8-head) active" if use_crowd else "AI detection active",
            )
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            logger.error("Error processing camera frame (%.1fms): %s", latency_ms, exc)
            return DetectionResult(
                total_count=self.counter.total_count,
                ai_unique_count=self.counter.ai_unique_count,
                manual_adjustment=self.counter.manual_adjustment,
                count_source="unavailable",
                is_genuine_ai=False,
                latency_ms=latency_ms,
                mode=self.mode,
                message=f"Frame processing error: {exc}",
            )


class VisionPipeline:
    """
    Shared YOLOv8 model loader for GatherIQ.
    Detects people only (COCO class 0: person) and provides per-session isolated trackers.
    """

    def __init__(
        self,
        model_name: str = "yolov8n.pt",
        crowd_model_name: str = "v8n-head.pt",
        conf_threshold: float = DEFAULT_CONF_THRESHOLD,
        crowd_conf_threshold: float = CROWD_CONF_THRESHOLD,
        crowd_idle_timeout_s: float = DEFAULT_CROWD_IDLE_TIMEOUT_S,
        exclusive_models: bool = EXCLUSIVE_MODELS,
    ) -> None:
        self.model_name = model_name
        self.crowd_model_name = crowd_model_name
        self.conf_threshold = conf_threshold
        self.crowd_conf_threshold = crowd_conf_threshold
        self.crowd_idle_timeout_s = max(0.0, float(crowd_idle_timeout_s))
        self.exclusive_models = bool(exclusive_models)
        self._model_lock = threading.RLock()
        self.model: Any = None
        self.crowd_model: Any = None
        self._yunet_detector: Any = None
        self.crowd_model_error: str | None = None
        self._crowd_last_used: float = 0.0
        self._crowd_unload_timer: threading.Timer | None = None
        self.is_ready = False
        self.status_message = "Initializing"
        self._initialize_model()
        self._default_tracker = SessionVisionTracker(self)

    @property
    def _tracked_ids(self) -> set[int]:
        return self._default_tracker.counter.counted_ids

    def _initialize_model(self) -> None:
        try:
            import numpy as np  # noqa: F401
            import cv2
            import torch
            from ultralytics import YOLO

            cpu_threads = max(1, int(os.getenv("GATHERIQ_TORCH_THREADS", "1")))
            try:
                torch.set_num_threads(cpu_threads)
                torch.set_num_interop_threads(1)
            except RuntimeError:
                pass
            cv2.setNumThreads(1)

            logger.info("Loading YOLO model: %s (cpu_threads=%d)", self.model_name, cpu_threads)
            self.model = YOLO(self.model_name)
            self.is_ready = True
            self.status_message = "Ready (YOLO + ByteTrack active)"
            logger.info("VisionPipeline ready: %s", self.status_message)
        except ImportError as exc:
            self.is_ready = False
            self.status_message = f"Computer vision runtime unavailable: {exc}. Please install Python 3.12 with opencv-python-headless and ultralytics."
            logger.warning("VisionPipeline unavailable: %s", self.status_message)
        except Exception as exc:
            self.is_ready = False
            self.status_message = f"Failed to load vision model: {exc}"
            logger.error("VisionPipeline init error: %s", exc)

    def _predict_boxes(
        self,
        model: Any,
        img: Any,
        *,
        classes: list[int] | None = None,
        conf: float | None = None,
        iou: float | None = None,
    ) -> Any:
        """Run serialized inference under inference_mode and release predictor buffers immediately."""
        import torch

        predict_kwargs: dict[str, Any] = {
            "source": img,
            "conf": self.conf_threshold if conf is None else conf,
            "imgsz": MAX_INFERENCE_DIM,
            "verbose": False,
        }
        if iou is not None:
            predict_kwargs["iou"] = iou
        if classes is not None:
            predict_kwargs["classes"] = classes

        with torch.inference_mode():
            results = model.predict(**predict_kwargs)

        boxes_np = None
        if results and len(results) > 0 and results[0].boxes is not None:
            boxes_np = results[0].boxes.cpu().numpy()

        # Clear Ultralytics predictor cached references so per-request tensors/images do not linger.
        del results
        predictor = getattr(model, "predictor", None)
        if predictor is not None:
            predictor.results = None
            predictor.batch = None
        return boxes_np

    def _get_standard_model(self) -> Any:
        with self._model_lock:
            if self.model is not None:
                if self.exclusive_models and self.crowd_model is not None:
                    self.unload_crowd_model()
                return self.model
            if not self.is_ready:
                return None
            if self.exclusive_models and self.crowd_model is not None:
                self.unload_crowd_model()
            try:
                from ultralytics import YOLO

                logger.info("Reloading Standard YOLO model: %s", self.model_name)
                self.model = YOLO(self.model_name)
                return self.model
            except Exception as exc:
                logger.error("Failed to reload standard YOLO model: %s", exc)
                return None

    def detect_persons(self, img: Any) -> Any:
        """Run YOLOv8 inference strictly filtered to COCO class 0 (person)."""
        with self._model_lock:
            model = self._get_standard_model()
            if model is None:
                return None
            return self._predict_boxes(model, img, classes=[0])

    def create_session_tracker(
        self,
        *,
        min_hits: int = 1,
        initial_manual_adjustment: int = 0,
        mode: str = "standard",
    ) -> SessionVisionTracker:
        return SessionVisionTracker(
            self,
            min_hits=min_hits,
            initial_manual_adjustment=initial_manual_adjustment,
            mode=mode,
        )

    def process_frame(self, frame_bytes: bytes) -> DetectionResult:
        return self._default_tracker.process_frame(frame_bytes)

    def _schedule_crowd_unload(self) -> None:
        if self.crowd_idle_timeout_s <= 0:
            return
        if self._crowd_unload_timer is not None:
            self._crowd_unload_timer.cancel()
        timer = threading.Timer(self.crowd_idle_timeout_s, self._unload_crowd_if_idle)
        timer.daemon = True
        timer.start()
        self._crowd_unload_timer = timer

    def _unload_crowd_if_idle(self) -> None:
        with self._model_lock:
            if self.crowd_model is None:
                return
            idle_for = time.monotonic() - self._crowd_last_used
            if idle_for >= self.crowd_idle_timeout_s:
                self.unload_crowd_model()
            else:
                remaining = max(0.5, self.crowd_idle_timeout_s - idle_for)
                timer = threading.Timer(remaining, self._unload_crowd_if_idle)
                timer.daemon = True
                timer.start()
                self._crowd_unload_timer = timer

    def unload_crowd_model(self) -> bool:
        """Unload the Dense Crowd YOLO head model to reclaim RAM on low-memory hosts."""
        with self._model_lock:
            if self._crowd_unload_timer is not None:
                self._crowd_unload_timer.cancel()
                self._crowd_unload_timer = None
            if self.crowd_model is None and self._yunet_detector is None:
                return False
            self.crowd_model = None
            self._yunet_detector = None
            _reclaim_memory()
            logger.info("Unloaded Dense Crowd YOLO head model to free RAM.")
            return True

    def _get_yunet_detector(self, cv2_mod: Any) -> Any:
        """Lazily load the 227KB MIT-licensed OpenCV YuNet detector for partial/overlapping heads."""
        with self._model_lock:
            if self._yunet_detector is not None:
                return self._yunet_detector
            face_det_cls = getattr(cv2_mod, "FaceDetectorYN", None)
            if face_det_cls is None:
                return None
            backend_root = Path(__file__).resolve().parents[2]
            candidates = [
                Path(YUNET_MODEL_NAME),
                backend_root / YUNET_MODEL_NAME,
            ]
            resolved = next((p for p in candidates if p.is_file()), None)
            if resolved is None:
                return None
            try:
                self._yunet_detector = face_det_cls.create(
                    str(resolved),
                    "",
                    (320, 320),
                    YUNET_CONF_THRESHOLD,
                    0.30,
                    500,
                )
                return self._yunet_detector
            except Exception as exc:
                logger.warning("Optional YuNet partial-head supplement unavailable: %s", exc)
                self._yunet_detector = None
                return None

    def _detect_crowd_yunet_norm(self, img: Any, cv2_mod: Any) -> list[tuple[float, float, float, float, float]]:
        """Detect partial upper heads and occluded overlapping faces cleanly in normalized coordinates."""
        with self._model_lock:
            det = self._get_yunet_detector(cv2_mod)
            if det is None:
                return []
            resized = _resize_for_inference(img, cv2_mod)
            rh, rw = resized.shape[:2]
            if rw < 16 or rh < 16:
                if resized is not img:
                    del resized
                return []
            try:
                det.setInputSize((rw, rh))
                _, faces = det.detect(resized)
            finally:
                if resized is not img:
                    del resized
            out: list[tuple[float, float, float, float, float]] = []
            if faces is not None:
                for row in faces:
                    x, y, bw, bh = row[:4]
                    if bw <= 2 or bh <= 2:
                        continue
                    out.append((
                        max(0.0, min(1.0, float(x) / rw)),
                        max(0.0, min(1.0, float(y - 0.15 * bh) / rh)),
                        max(0.0, min(1.0, float(x + bw) / rw)),
                        max(0.0, min(1.0, float(y + bh) / rh)),
                        float(row[-1]),
                    ))
            return out

    def _get_crowd_model(self) -> Any:
        with self._model_lock:
            if self.crowd_model is not None:
                self._crowd_last_used = time.monotonic()
                self._schedule_crowd_unload()
                return self.crowd_model
            if not self.is_ready:
                return None
            try:
                from ultralytics import YOLO

                backend_root = Path(__file__).resolve().parents[2]
                candidates = [
                    Path(self.crowd_model_name),
                    backend_root / self.crowd_model_name,
                ]
                resolved = next((p for p in candidates if p.is_file()), None)
                if resolved is None:
                    self.crowd_model_error = f"Dense crowd model weights not found ({self.crowd_model_name})."
                    logger.warning(self.crowd_model_error)
                    return None

                if self.exclusive_models and self.model is not None:
                    self.model = None
                    _reclaim_memory()
                    logger.info("Unloaded Standard YOLO model before loading Dense Crowd model (exclusive RAM mode).")

                logger.info("Loading Dense Crowd YOLO head model: %s", resolved)
                self.crowd_model = YOLO(str(resolved))
                self.crowd_model_error = None
                self._crowd_last_used = time.monotonic()
                self._schedule_crowd_unload()
                return self.crowd_model
            except Exception as exc:
                self.crowd_model_error = f"Failed to load dense crowd model: {exc}"
                logger.error(self.crowd_model_error)
                return None

    def detect_crowd_heads(self, img: Any) -> Any:
        """Run YOLOv8-head inference for dense/overlapping crowds."""
        with self._model_lock:
            model = self._get_crowd_model()
            if model is None:
                return None
            self._crowd_last_used = time.monotonic()
            boxes_np = self._predict_boxes(
                model,
                img,
                conf=self.crowd_conf_threshold,
                iou=CROWD_IOU_THRESHOLD,
            )
            self._crowd_last_used = time.monotonic()
            self._schedule_crowd_unload()
            return boxes_np

    def _detect_crowd_heads_tiled(self, raw_img: Any, cv2_mod: Any) -> list[tuple[float, float, float, float, float]]:
        """
        Run sequential global + 2x2 overlapping tiles with one loaded head model for
        high-resolution photographs so distant small heads are recovered without concurrent RAM spikes.
        """
        h, w = raw_img.shape[:2]
        collected: list[tuple[float, float, float, float, float]] = []

        def _run_crop(crop_img: Any) -> list[tuple[float, float, float, float, float]]:
            resized = _resize_for_inference(crop_img, cv2_mod)
            ch, cw = resized.shape[:2]
            b_np = self.detect_crowd_heads(resized)
            if resized is not crop_img:
                del resized
            out: list[tuple[float, float, float, float, float]] = []
            if b_np is not None and len(b_np) > 0:
                for i in range(len(b_np)):
                    x1, y1, x2, y2 = b_np.xyxy[i]
                    out.append((
                        max(0.0, min(1.0, float(x1) / cw)),
                        max(0.0, min(1.0, float(y1) / ch)),
                        max(0.0, min(1.0, float(x2) / cw)),
                        max(0.0, min(1.0, float(y2) / ch)),
                        float(b_np.conf[i]),
                    ))
            return out

        collected.extend(_run_crop(raw_img))

        half = 0.625  # 2x2 grid with 25% overlap across interior seams
        for ry1, ry2 in ((0.0, half), (1.0 - half, 1.0)):
            for rx1, rx2 in ((0.0, half), (1.0 - half, 1.0)):
                px1, py1 = int(round(rx1 * w)), int(round(ry1 * h))
                px2, py2 = int(round(rx2 * w)), int(round(ry2 * h))
                tile = raw_img[py1:py2, px1:px2]
                th, tw = tile.shape[:2]
                for tx1, ty1, tx2, ty2, score in _run_crop(tile):
                    # Discard thin clipped slivers flush against internal tile seams
                    if (
                        (rx1 > 0.0 and tx1 < 0.015 and (tx2 - tx1) < 0.06)
                        or (rx2 < 1.0 and tx2 > 0.985 and (tx2 - tx1) < 0.06)
                        or (ry1 > 0.0 and ty1 < 0.015 and (ty2 - ty1) < 0.06)
                        or (ry2 < 1.0 and ty2 > 0.985 and (ty2 - ty1) < 0.06)
                    ):
                        continue
                    collected.append((
                        max(0.0, min(1.0, (px1 + tx1 * tw) / w)),
                        max(0.0, min(1.0, (py1 + ty1 * th) / h)),
                        max(0.0, min(1.0, (px1 + tx2 * tw) / w)),
                        max(0.0, min(1.0, (py1 + ty2 * th) / h)),
                        score,
                    ))
                del tile

        return _merge_tiled_boxes(collected, iou_thresh=CROWD_IOU_THRESHOLD, iomin_thresh=0.65)

    def detect_still_image(self, frame_bytes: bytes, mode: str = "standard") -> StillImageDetectionResult:
        """
        Run genuine YOLOv8 detection on a single still image in memory,
        draw bounding boxes + confidence labels, and return the annotated JPEG as a data URI.
        mode="standard" uses yolov8n.pt (COCO person); mode="crowd" uses v8n-head.pt (dense crowd heads).
        """
        t0 = time.perf_counter()
        use_crowd = mode == "crowd"

        if not self.is_ready:
            return StillImageDetectionResult(
                count=0,
                count_source="unavailable",
                is_genuine_ai=False,
                message=self.status_message,
            )

        if use_crowd and self._get_crowd_model() is None:
            return StillImageDetectionResult(
                count=0,
                count_source="unavailable",
                is_genuine_ai=False,
                message=self.crowd_model_error or "Dense crowd AI model is unavailable.",
            )

        if not frame_bytes:
            return StillImageDetectionResult(
                count=0,
                count_source="unavailable",
                is_genuine_ai=False,
                message="Empty image file received.",
            )

        try:
            import base64
            import cv2
            import numpy as np

            raw_img = _decode_raw_image(frame_bytes, cv2, np)
            del frame_bytes
            if raw_img is None:
                return StillImageDetectionResult(
                    count=0,
                    count_source="unavailable",
                    is_genuine_ai=False,
                    message="Invalid or corrupted image file.",
                )

            use_tiled_crowd = use_crowd and CROWD_TILE_MIN_DIM > 0 and max(raw_img.shape[:2]) >= CROWD_TILE_MIN_DIM
            norm_detections: list[tuple[float, float, float, float, float]] = []

            if use_tiled_crowd:
                norm_detections = self._detect_crowd_heads_tiled(raw_img, cv2)
                img = _resize_for_inference(raw_img, cv2)
                if img is not raw_img:
                    del raw_img
                frame_h, frame_w = img.shape[:2]
                yunet_norm = self._detect_crowd_yunet_norm(img, cv2)
                norm_detections = _fuse_head_and_yunet_boxes(norm_detections, yunet_norm)
            else:
                img = _resize_for_inference(raw_img, cv2)
                if img is not raw_img:
                    del raw_img
                frame_h, frame_w = img.shape[:2]
                boxes_np = self.detect_crowd_heads(img) if use_crowd else self.detect_persons(img)
                if boxes_np is not None and len(boxes_np) > 0:
                    for i in range(len(boxes_np)):
                        xyxy = boxes_np.xyxy[i]
                        score = float(boxes_np.conf[i])
                        norm_detections.append((
                            max(0.0, min(1.0, float(xyxy[0]) / frame_w)),
                            max(0.0, min(1.0, float(xyxy[1]) / frame_h)),
                            max(0.0, min(1.0, float(xyxy[2]) / frame_w)),
                            max(0.0, min(1.0, float(xyxy[3]) / frame_h)),
                            score,
                        ))
                del boxes_np
                if use_crowd:
                    yunet_norm = self._detect_crowd_yunet_norm(img, cv2)
                    norm_detections = _fuse_head_and_yunet_boxes(norm_detections, yunet_norm)

            annotated = img
            out_boxes: list[dict[str, Any]] = []
            confidences: list[float] = []

            for nx1, ny1, nx2, ny2, score in norm_detections:
                confidences.append(score)
                out_boxes.append({
                    "x1": round(nx1, 4),
                    "y1": round(ny1, 4),
                    "x2": round(nx2, 4),
                    "y2": round(ny2, 4),
                    "confidence": round(score, 2),
                })

                px1, py1 = max(0, int(round(nx1 * frame_w))), max(0, int(round(ny1 * frame_h)))
                px2, py2 = min(frame_w - 1, int(round(nx2 * frame_w))), min(frame_h - 1, int(round(ny2 * frame_h)))
                cv2.rectangle(annotated, (px1, py1), (px2, py2), (74, 163, 22), 2)
                label = f"Person {int(round(score * 100))}%"
                cv2.putText(
                    annotated,
                    label,
                    (px1, max(16, py1 - 6)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.5,
                    (74, 163, 22),
                    2,
                    cv2.LINE_AA,
                )

            ok, jpg_buf = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
            if not ok:
                raise RuntimeError("Failed to encode annotated JPEG image.")
            b64_out = base64.b64encode(jpg_buf.tobytes()).decode("ascii")
            annotated_uri = f"data:image/jpeg;base64,{b64_out}"
            del jpg_buf, annotated, img, norm_detections, b64_out
            _reclaim_memory()
            rss_mb = get_process_rss_mb()
            memory_pressure = rss_mb >= MEMORY_PAUSE_THRESHOLD_MB if rss_mb > 0 else False

            avg_conf = sum(confidences) / len(confidences) if confidences else 0.0
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            count = len(out_boxes)
            logger.info(
                "Still-image CV mode=%s frame=%dx%d detected_people=%d avg_conf=%.2f latency=%.1fms rss=%.1fMB",
                mode,
                frame_w,
                frame_h,
                count,
                avg_conf,
                latency_ms,
                rss_mb,
            )

            mode_label = "Dense Crowd AI (YOLOv8-head)" if use_crowd else "YOLOv8"
            return StillImageDetectionResult(
                count=count,
                count_source="ai",
                is_genuine_ai=True,
                confidence=round(avg_conf, 2),
                boxes=out_boxes,
                annotated_image=annotated_uri,
                frame_width=frame_w,
                frame_height=frame_h,
                latency_ms=latency_ms,
                mode=mode,
                rss_mb=rss_mb,
                memory_threshold_mb=MEMORY_PAUSE_THRESHOLD_MB,
                memory_pressure=memory_pressure,
                message=f"Detected {count} {'person' if count == 1 else 'people'} using {mode_label}.",
            )
        except Exception as exc:
            _reclaim_memory()
            rss_mb = get_process_rss_mb()
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            logger.error("Still-image CV error (%.1fms): %s", latency_ms, exc)
            return StillImageDetectionResult(
                count=0,
                count_source="unavailable",
                is_genuine_ai=False,
                latency_ms=latency_ms,
                mode=mode,
                rss_mb=rss_mb,
                memory_threshold_mb=MEMORY_PAUSE_THRESHOLD_MB,
                memory_pressure=rss_mb >= MEMORY_PAUSE_THRESHOLD_MB if rss_mb > 0 else False,
                message=str(exc) if isinstance(exc, ValueError) else f"Image processing error: {exc}",
            )

    def reset_session(self) -> None:
        self._default_tracker.reset()


# Global shared model loader instance
vision_pipeline = VisionPipeline()
