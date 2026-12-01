import asyncio
import base64
import os
from typing import Literal
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.cv.pipeline import (
    MAX_IMAGE_DIMENSION,
    MEMORY_PAUSE_THRESHOLD_MB,
    _reclaim_memory,
    get_process_rss_mb,
    vision_pipeline,
)
from app.database import get_db
from app.models import AttendanceSession, User
from app.security import get_current_user

router = APIRouter()

MAX_STILL_IMAGE_BYTES = int(os.getenv("GATHERIQ_MAX_STILL_IMAGE_BYTES", str(5 * 1024 * 1024)))
MAX_BATCH_IMAGES = int(os.getenv("GATHERIQ_MAX_BATCH_IMAGES", "15"))


class StillImageDetectRequest(BaseModel):
    image: str = Field(..., min_length=1)
    session_id: uuid.UUID | None = None
    mode: Literal["standard", "crowd"] = "standard"


class StillImageDetectResponse(BaseModel):
    count: int
    count_source: str
    is_genuine_ai: bool
    confidence: float
    boxes: list[dict]
    annotated_image: str
    frame_width: int
    frame_height: int
    latency_ms: float
    message: str
    rss_mb: float = 0.0
    memory_threshold_mb: float = MEMORY_PAUSE_THRESHOLD_MB
    memory_pressure: bool = False


class CVStatusResponse(BaseModel):
    is_ready: bool
    status_message: str
    crowd_model_loaded: bool
    rss_mb: float
    memory_threshold_mb: float
    memory_pressure: bool
    max_batch_images: int
    max_image_bytes: int
    max_image_dimension: int


class CVReclaimRequest(BaseModel):
    unload_crowd: bool = False


@router.get("/status", response_model=CVStatusResponse)
def get_cv_status(current_user: User = Depends(get_current_user)):
    rss_mb = get_process_rss_mb()
    return CVStatusResponse(
        is_ready=vision_pipeline.is_ready,
        status_message=vision_pipeline.status_message,
        crowd_model_loaded=vision_pipeline.crowd_model is not None,
        rss_mb=rss_mb,
        memory_threshold_mb=MEMORY_PAUSE_THRESHOLD_MB,
        memory_pressure=rss_mb >= MEMORY_PAUSE_THRESHOLD_MB if rss_mb > 0 else False,
        max_batch_images=MAX_BATCH_IMAGES,
        max_image_bytes=MAX_STILL_IMAGE_BYTES,
        max_image_dimension=MAX_IMAGE_DIMENSION,
    )


@router.post("/reclaim", response_model=CVStatusResponse)
def reclaim_cv_memory(
    payload: CVReclaimRequest | None = None,
    current_user: User = Depends(get_current_user),
):
    if payload and payload.unload_crowd:
        vision_pipeline.unload_crowd_model()
    _reclaim_memory()
    rss_mb = get_process_rss_mb()
    return CVStatusResponse(
        is_ready=vision_pipeline.is_ready,
        status_message=vision_pipeline.status_message,
        crowd_model_loaded=vision_pipeline.crowd_model is not None,
        rss_mb=rss_mb,
        memory_threshold_mb=MEMORY_PAUSE_THRESHOLD_MB,
        memory_pressure=rss_mb >= MEMORY_PAUSE_THRESHOLD_MB if rss_mb > 0 else False,
        max_batch_images=MAX_BATCH_IMAGES,
        max_image_bytes=MAX_STILL_IMAGE_BYTES,
        max_image_dimension=MAX_IMAGE_DIMENSION,
    )


@router.post("/detect-image", response_model=StillImageDetectResponse)
async def detect_still_image(
    payload: StillImageDetectRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if current_user.role == "super_admin" or current_user.church_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Church administrator account required.",
        )

    b64_str = payload.image.strip()
    payload.image = ""  # Release multi-MB base64 input string before decoding & inference
    if "," in b64_str:
        b64_str = b64_str.split(",", 1)[1]

    try:
        frame_bytes = base64.b64decode(b64_str, validate=True)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid base64 image data.",
        ) from exc
    finally:
        del b64_str

    if len(frame_bytes) > MAX_STILL_IMAGE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Image exceeds maximum allowed size (5 MB).",
        )

    result = await asyncio.to_thread(vision_pipeline.detect_still_image, frame_bytes, payload.mode)
    del frame_bytes

    if result.is_genuine_ai and payload.session_id is not None:
        session = db.scalar(
            select(AttendanceSession).where(
                AttendanceSession.id == payload.session_id,
                AttendanceSession.church_id == current_user.church_id,
            )
        )
        if session and session.status in {"ready", "recording", "paused"}:
            session.total_count = result.count
            session.count_source = "ai"
            db.commit()

    return StillImageDetectResponse(
        count=result.count,
        count_source=result.count_source,
        is_genuine_ai=result.is_genuine_ai,
        confidence=result.confidence,
        boxes=result.boxes,
        annotated_image=result.annotated_image,
        frame_width=result.frame_width,
        frame_height=result.frame_height,
        latency_ms=result.latency_ms,
        message=result.message,
        rss_mb=result.rss_mb,
        memory_threshold_mb=result.memory_threshold_mb,
        memory_pressure=result.memory_pressure,
    )
