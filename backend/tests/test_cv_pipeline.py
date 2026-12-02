import os
from unittest.mock import patch

import numpy as np

from app.cv.pipeline import AttendanceCounter, VisionPipeline, vision_pipeline


def _encode_blank_jpeg(width: int = 640, height: int = 480) -> bytes:
    import cv2

    img = np.zeros((height, width, 3), dtype=np.uint8)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return buf.tobytes()


def test_real_yolo_model_initialization():
    """Real integration check: YOLOv8 + ByteTrack initializes cleanly in this environment."""
    assert vision_pipeline.is_ready is True
    assert vision_pipeline.model is not None
    assert "Ready" in vision_pipeline.status_message


def test_real_yolo_inference_on_blank_frame():
    """Real model inference on a valid blank JPEG returns 0 people and does not fabricate counts."""
    frame_bytes = _encode_blank_jpeg(800, 600)
    tracker = vision_pipeline.create_session_tracker()
    res = tracker.process_frame(frame_bytes)
    assert res.is_genuine_ai is True
    assert res.count_source == "ai"
    assert res.active_in_frame == 0
    assert res.total_count == 0
    assert res.frame_width <= 640
    assert res.frame_height <= 640
    assert res.latency_ms >= 0.0


def test_real_yolo_inference_on_sample_people_image_if_present():
    """Real model inference on ultralytics bundled zidane/bus asset (if installed) detects only person class."""
    import ultralytics

    assets_dir = os.path.join(os.path.dirname(ultralytics.__file__), "assets")
    bus_path = os.path.join(assets_dir, "bus.jpg")
    if not os.path.exists(bus_path):
        return  # asset not bundled in this wheel

    with open(bus_path, "rb") as f:
        frame_bytes = f.read()

    tracker = vision_pipeline.create_session_tracker()
    res1 = tracker.process_frame(frame_bytes)
    assert res1.is_genuine_ai is True
    assert res1.count_source == "ai"
    assert res1.active_in_frame >= 1
    assert res1.ai_unique_count == res1.active_in_frame
    assert all(b["confidence"] >= 0.35 for b in res1.boxes)

    # Repeated identical frame must NOT inflate unique attendance total
    res2 = tracker.process_frame(frame_bytes)
    assert res2.is_genuine_ai is True
    assert res2.total_count == res1.total_count


def test_invalid_and_empty_frames():
    tracker = vision_pipeline.create_session_tracker()

    empty_res = tracker.process_frame(b"")
    assert empty_res.is_genuine_ai is False
    assert empty_res.count_source == "unavailable"
    assert "Empty" in empty_res.message

    bad_res = tracker.process_frame(b"not_a_valid_jpeg_frame")
    assert bad_res.is_genuine_ai is False
    assert bad_res.count_source == "unavailable"
    assert "Invalid" in bad_res.message


def test_attendance_counter_unit_tracking_and_manual_separation():
    """Unit test (no model): verifies deduplication, temporary disappearance, and manual separation."""
    counter = AttendanceCounter(min_hits=1)

    # Frame 1: two people tracked
    assert counter.update([1, 2]) == 2
    # Repeated frames: same IDs must NOT increment count
    assert counter.update([1, 2]) == 2
    assert counter.update([1, 2]) == 2
    # Temporary disappearance: count preserved
    assert counter.update([]) == 2
    # Re-acquired with same IDs + 1 new person
    assert counter.update([1, 2, 3]) == 3
    assert counter.ai_unique_count == 3

    # Manual adjustment stays separate from AI unique count
    assert counter.adjust_manual(2) == 5
    assert counter.ai_unique_count == 3
    assert counter.manual_adjustment == 2

    counter.reset()
    assert counter.total_count == 0
    assert counter.ai_unique_count == 0
    assert counter.manual_adjustment == 0


def test_per_session_tracker_isolation():
    """Two concurrent sessions must never share ByteTrack or AttendanceCounter state."""
    tracker_a = vision_pipeline.create_session_tracker()
    tracker_b = vision_pipeline.create_session_tracker()

    tracker_a.counter.update([10, 11, 12])
    assert tracker_a.counter.total_count == 3
    assert tracker_b.counter.total_count == 0

    tracker_a.reset()
    assert tracker_a.counter.total_count == 0
    assert tracker_b.counter.total_count == 0


def test_ai_unavailable_never_fabricates_counts():
    """Mocked unavailable runtime must honestly report unavailable and 0 count."""
    with patch.object(VisionPipeline, "_initialize_model", return_value=None):
        p = VisionPipeline()
        p.is_ready = False
        p.status_message = "Computer vision runtime unavailable"
        res = p.process_frame(b"fake_bytes")
        assert res.is_genuine_ai is False
        assert res.count_source == "unavailable"
        assert res.total_count == 0
        assert "unavailable" in res.message.lower()


def test_cv_pipeline_reset():
    vision_pipeline._tracked_ids.add(101)
    vision_pipeline.reset_session()
    assert len(vision_pipeline._tracked_ids) == 0


def test_still_image_detection_endpoint_with_real_people_image(client, auth_headers_a):
    """Priority 1 + 3: Real YOLOv8 still-image detection via POST /api/cv/detect-image."""
    import base64
    import cv2
    import ultralytics

    assets_dir = os.path.join(os.path.dirname(ultralytics.__file__), "assets")
    bus_path = os.path.join(assets_dir, "bus.jpg")
    if not os.path.exists(bus_path):
        return

    with open(bus_path, "rb") as f:
        b64_in = base64.b64encode(f.read()).decode("ascii")

    sess_res = client.post(
        "/api/sessions",
        json={"service_name": "Sunday Service", "service_type": "Sunday Service", "attendance_date": "2026-11-15"},
        headers=auth_headers_a,
    )
    assert sess_res.status_code == 201
    session_id = sess_res.json()["id"]

    res = client.post(
        "/api/cv/detect-image",
        json={"image": f"data:image/jpeg;base64,{b64_in}", "session_id": session_id},
        headers=auth_headers_a,
    )
    assert res.status_code == 200
    data = res.json()
    assert data["is_genuine_ai"] is True
    assert data["count_source"] == "ai"
    assert data["count"] >= 1
    assert len(data["boxes"]) == data["count"]
    assert data["confidence"] >= 0.35
    assert data["annotated_image"].startswith("data:image/jpeg;base64,")

    # Verify annotated_image decodes to a real JPEG matching returned dimensions
    raw_out = base64.b64decode(data["annotated_image"].split(",", 1)[1])
    decoded = cv2.imdecode(np.frombuffer(raw_out, np.uint8), cv2.IMREAD_COLOR)
    assert decoded is not None
    assert decoded.shape[1] == data["frame_width"]
    assert decoded.shape[0] == data["frame_height"]

    # Verify session count persisted as AI count
    get_sess = client.get(f"/api/sessions/{session_id}", headers=auth_headers_a)
    assert get_sess.status_code == 200
    assert get_sess.json()["total_count"] == data["count"]
    assert get_sess.json()["count_source"] == "ai"


def test_still_image_detection_invalid_image(client, auth_headers_a):
    import base64

    bad_b64 = base64.b64encode(b"not_an_image").decode("ascii")
    res = client.post(
        "/api/cv/detect-image",
        json={"image": f"data:image/jpeg;base64,{bad_b64}"},
        headers=auth_headers_a,
    )
    assert res.status_code == 200
    data = res.json()
    assert data["is_genuine_ai"] is False
    assert data["count_source"] == "unavailable"
    assert data["count"] == 0


def test_websocket_real_frame_processing_and_manual_distinction(client, auth_headers_a):
    """Priority 3: Real WebSocket frame inference, duplicate-frame safety, and manual/AI distinction."""
    import base64
    import ultralytics

    assets_dir = os.path.join(os.path.dirname(ultralytics.__file__), "assets")
    bus_path = os.path.join(assets_dir, "bus.jpg")
    if not os.path.exists(bus_path):
        return

    with open(bus_path, "rb") as f:
        b64_in = base64.b64encode(f.read()).decode("ascii")

    sess_res = client.post(
        "/api/sessions",
        json={"service_name": "Sunday Service", "service_type": "Sunday Service", "attendance_date": "2026-11-15"},
        headers=auth_headers_a,
    )
    assert sess_res.status_code == 201
    session_id = sess_res.json()["id"]
    token = auth_headers_a["Authorization"].split(" ", 1)[1]

    with client.websocket_connect(f"/api/ws/session/{session_id}?token={token}") as ws:
        conn = ws.receive_json()
        assert conn["type"] == "connected"
        assert conn["cv_ready"] is True

        ws.send_json({"type": "frame", "image": f"data:image/jpeg;base64,{b64_in}"})
        det1 = ws.receive_json()
        assert det1["type"] == "detection_result"
        assert det1["is_genuine_ai"] is True
        assert det1["count_source"] == "ai"
        assert det1["total_count"] >= 1
        ai_count = det1["ai_unique_count"]

        # Repeated identical frame must not inflate total_count
        ws.send_json({"type": "frame", "image": f"data:image/jpeg;base64,{b64_in}"})
        det2 = ws.receive_json()
        assert det2["total_count"] == det1["total_count"]
        assert det2["ai_unique_count"] == ai_count

        # Manual adjustment stays separate from ai_unique_count
        ws.send_json({"type": "manual_adjust", "delta": 2})
        upd = ws.receive_json()
        assert upd["type"] == "count_update"
        assert upd["ai_unique_count"] == ai_count
        assert upd["manual_adjustment"] == 2
        assert upd["total_count"] == ai_count + 2


def test_crowd_model_auto_unload_and_manual_unload():
    """Dense Crowd model unloads automatically after idle timeout to save RAM."""
    import time

    pipe = VisionPipeline(crowd_idle_timeout_s=0.15)
    assert pipe.crowd_model is None
    assert pipe.unload_crowd_model() is False

    model = pipe._get_crowd_model()
    assert model is not None
    assert pipe.crowd_model is not None

    # Wait past idle timeout and confirm automatic unload
    deadline = time.monotonic() + 2.0
    while pipe.crowd_model is not None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pipe.crowd_model is None

    # Reload and verify explicit unload works immediately
    assert pipe._get_crowd_model() is not None
    assert pipe.unload_crowd_model() is True
    assert pipe.crowd_model is None


def test_websocket_live_dense_crowd_mode_switch(client, auth_headers_a):
    """WebSocket live session supports switching between standard and dense crowd modes."""
    import base64
    import ultralytics

    assets_dir = os.path.join(os.path.dirname(ultralytics.__file__), "assets")
    bus_path = os.path.join(assets_dir, "bus.jpg")
    if not os.path.exists(bus_path):
        return

    with open(bus_path, "rb") as f:
        b64_in = base64.b64encode(f.read()).decode("ascii")

    sess_res = client.post(
        "/api/sessions",
        json={"service_name": "Crowd Live Service", "service_type": "Sunday Service", "attendance_date": "2026-11-16"},
        headers=auth_headers_a,
    )
    assert sess_res.status_code == 201
    session_id = sess_res.json()["id"]
    token = auth_headers_a["Authorization"].split(" ", 1)[1]

    with client.websocket_connect(f"/api/ws/session/{session_id}?token={token}") as ws:
        conn = ws.receive_json()
        assert conn["type"] == "connected"
        assert conn["mode"] == "standard"

        ws.send_json({"type": "set_mode", "mode": "crowd"})
        mode_msg = ws.receive_json()
        assert mode_msg["type"] == "mode_updated"
        assert mode_msg["mode"] == "crowd"

        ws.send_json({"type": "frame", "image": f"data:image/jpeg;base64,{b64_in}", "mode": "crowd"})
        det = ws.receive_json()
        assert det["type"] == "detection_result"
        assert det["mode"] == "crowd"
        assert det["is_genuine_ai"] is True
        assert det["count_source"] == "ai"
        assert "Dense Crowd AI" in det["message"]


def test_predictor_buffers_released_and_large_jpeg_downscaled():
    """Verify Ultralytics predictor references are cleared and oversized JPEGs decode safely."""
    import cv2
    import ultralytics

    assets_dir = os.path.join(os.path.dirname(ultralytics.__file__), "assets")
    bus_path = os.path.join(assets_dir, "bus.jpg")
    if not os.path.exists(bus_path):
        return

    orig_img = cv2.imread(bus_path)
    assert orig_img is not None
    large_img = cv2.resize(orig_img, (3240, 4050), interpolation=cv2.INTER_LINEAR)
    ok, buf = cv2.imencode(".jpg", large_img, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    assert ok

    res = vision_pipeline.detect_still_image(buf.tobytes(), mode="standard")
    assert res.is_genuine_ai is True
    assert res.count >= 1
    assert max(res.frame_width, res.frame_height) <= 640

    predictor = getattr(vision_pipeline.model, "predictor", None)
    assert predictor is not None
    assert predictor.results is None
    assert predictor.batch is None


def test_concurrent_standard_and_unload_locking():
    """Concurrent detect_still_image calls serialize cleanly under _model_lock."""
    from concurrent.futures import ThreadPoolExecutor

    frame_bytes = _encode_blank_jpeg(800, 600)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(vision_pipeline.detect_still_image, frame_bytes, "standard")
        f2 = pool.submit(vision_pipeline.detect_still_image, frame_bytes, "standard")
        r1, r2 = f1.result(), f2.result()

    assert r1.is_genuine_ai is True and r1.count == 0
    assert r2.is_genuine_ai is True and r2.count == 0


def test_cv_status_reclaim_and_dimension_guard(client, auth_headers_a):
    """Verify /api/cv/status, /api/cv/reclaim, and header dimension bomb rejection."""
    import base64
    import io
    from PIL import Image

    st_res = client.get("/api/cv/status", headers=auth_headers_a)
    assert st_res.status_code == 200
    st = st_res.json()
    assert st["is_ready"] is True
    assert st["max_batch_images"] >= 1
    assert st["memory_threshold_mb"] > 0
    assert st["rss_mb"] > 0

    rec_res = client.post("/api/cv/reclaim", json={"unload_crowd": True}, headers=auth_headers_a)
    assert rec_res.status_code == 200
    assert rec_res.json()["crowd_model_loaded"] is False

    # Construct a compressed 9000x9000 PNG (> MAX_IMAGE_DIMENSION=8192) to verify header rejection
    img = Image.new("RGB", (9000, 9000), color=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=9)
    raw_png = buf.getvalue()
    assert len(raw_png) < 5 * 1024 * 1024  # Fits under 5 MB byte cap, triggers dimension guard

    b64_png = base64.b64encode(raw_png).decode("ascii")
    det_res = client.post(
        "/api/cv/detect-image",
        json={"image": f"data:image/png;base64,{b64_png}", "mode": "standard"},
        headers=auth_headers_a,
    )
    assert det_res.status_code == 200
    data = det_res.json()
    assert data["is_genuine_ai"] is False
    assert data["count_source"] == "unavailable"
    assert "exceed maximum allowed size" in data["message"].lower()


def test_batch_sequential_accumulation_and_single_record_confirm(client, auth_headers_a):
    """Simulate a sequential batch with a failed image, ensure no early save, and confirm one record."""
    import base64
    import ultralytics

    assets_dir = os.path.join(os.path.dirname(ultralytics.__file__), "assets")
    bus_path = os.path.join(assets_dir, "bus.jpg")
    if not os.path.exists(bus_path):
        return

    with open(bus_path, "rb") as f:
        b64_valid = base64.b64encode(f.read()).decode("ascii")
    b64_bad = base64.b64encode(b"corrupt_image_bytes").decode("ascii")

    sess_res = client.post(
        "/api/sessions",
        json={"service_name": "Batch Service", "service_type": "Sunday Service", "attendance_date": "2026-11-22"},
        headers=auth_headers_a,
    )
    assert sess_res.status_code == 201
    session_id = sess_res.json()["id"]

    # Process image 1, failed image 2, and image 3 without passing session_id
    r1 = client.post("/api/cv/detect-image", json={"image": f"data:image/jpeg;base64,{b64_valid}", "mode": "standard"}, headers=auth_headers_a).json()
    r2 = client.post("/api/cv/detect-image", json={"image": f"data:image/jpeg;base64,{b64_bad}", "mode": "standard"}, headers=auth_headers_a).json()
    r3 = client.post("/api/cv/detect-image", json={"image": f"data:image/jpeg;base64,{b64_valid}", "mode": "standard"}, headers=auth_headers_a).json()

    assert r1["is_genuine_ai"] is True and r1["count"] >= 1 and r1["rss_mb"] > 0
    assert r2["is_genuine_ai"] is False and r2["count"] == 0
    assert r3["is_genuine_ai"] is True and r3["count"] == r1["count"]

    # Session must still have total_count=0 and status='ready' before explicit Confirm & Save
    mid_sess = client.get(f"/api/sessions/{session_id}", headers=auth_headers_a).json()
    assert mid_sess["total_count"] == 0
    assert mid_sess["status"] == "ready"

    cumulative = r1["count"] + r3["count"]
    assert client.post(f"/api/sessions/{session_id}/start", headers=auth_headers_a).status_code == 200
    assert client.post(f"/api/sessions/{session_id}/count", json={"total_count": cumulative, "count_source": "ai"}, headers=auth_headers_a).status_code == 200
    assert client.post(f"/api/sessions/{session_id}/end", headers=auth_headers_a).status_code == 200
    assert client.post(f"/api/sessions/{session_id}/confirm", headers=auth_headers_a).status_code == 200
    # Repeated confirm stays idempotent and keeps only one session record
    assert client.post(f"/api/sessions/{session_id}/confirm", headers=auth_headers_a).status_code == 200

    all_sessions = client.get("/api/sessions", headers=auth_headers_a).json()
    matching = [s for s in all_sessions if s["id"] == session_id]
    assert len(matching) == 1
    assert matching[0]["total_count"] == cumulative
    assert matching[0]["status"] == "Confirmed"
    assert matching[0]["count_source"] == "ai"


def test_exclusive_model_switching_never_keeps_both_loaded():
    """Verify Standard <-> Dense Crowd switches sequentially without holding both models in RAM."""
    pipe = VisionPipeline(crowd_idle_timeout_s=0.0, exclusive_models=True)
    assert pipe.model is not None
    assert pipe.crowd_model is None

    frame_bytes = _encode_blank_jpeg(800, 600)
    res_crowd = pipe.detect_still_image(frame_bytes, mode="crowd")
    assert res_crowd.is_genuine_ai is True
    assert pipe.crowd_model is not None
    assert pipe.model is None  # Standard unloaded while crowd is active

    res_std = pipe.detect_still_image(frame_bytes, mode="standard")
    assert res_std.is_genuine_ai is True
    assert pipe.model is not None
    assert pipe.crowd_model is None  # Crowd unloaded when returning to standard


def test_dense_crowd_adaptive_tiling_and_deduplication():
    """Verify high-res (>=1000px) Dense Crowd detection runs sequential tiling and deduplicates overlaps."""
    import cv2
    from app.cv.pipeline import _merge_tiled_boxes

    # Unit check on cross-tile NMS/IoMin merge
    merged = _merge_tiled_boxes([
        (0.10, 0.10, 0.20, 0.20, 0.90),
        (0.105, 0.105, 0.205, 0.205, 0.70),  # duplicate across tile overlap
        (0.50, 0.50, 0.60, 0.60, 0.85),      # distinct second head
    ])
    assert len(merged) == 2

    # Integration check on distant small-person scene if scratch/reference asset or bus.jpg exists
    import ultralytics

    assets_dir = os.path.join(os.path.dirname(ultralytics.__file__), "assets")
    zidane_path = os.path.join(assets_dir, "zidane.jpg")
    if not os.path.exists(zidane_path):
        return
    z_img = cv2.imread(zidane_path)
    assert z_img is not None
    # Embed small 160x90 group in center of 1280x720 frame to verify tiled small-head recovery
    canvas = np.full((720, 1280, 3), (210, 210, 215), dtype=np.uint8)
    patch = cv2.resize(z_img, (160, 90), interpolation=cv2.INTER_AREA)
    canvas[315:405, 560:720] = patch
    ok, buf = cv2.imencode(".jpg", canvas)
    assert ok

    res = vision_pipeline.detect_still_image(buf.tobytes(), mode="crowd")
    assert res.is_genuine_ai is True
    assert res.count == 2  # Recover both small distant heads without duplicate tile counts
    assert max(res.frame_width, res.frame_height) <= 640


def test_dense_crowd_occlusion_fusion_and_deduplication():
    """
    Verify _fuse_head_and_yunet_boxes deduplicates same-head overlap while keeping
    distinct overlapping rear heads, and verify partial/overlapping crowd detection + cleanup.
    """
    from app.cv.pipeline import _fuse_head_and_yunet_boxes

    # Overlapping foreground head (0.15..0.27, 0.38..0.71) + rear head behind/above (0.08..0.20, 0.16..0.45)
    head_boxes = [
        (0.1469, 0.3750, 0.2656, 0.7143, 0.88),
    ]
    yunet_boxes = [
        (0.1550, 0.4000, 0.2550, 0.6500, 0.92),  # duplicate on same foreground head
        (0.0813, 0.1607, 0.2000, 0.4536, 0.78),  # distinct overlapping rear head
    ]
    fused = _fuse_head_and_yunet_boxes(head_boxes, yunet_boxes)
    assert len(fused) == 2

    # High-confidence close-up full faces subsume small facial fragments (e.g. eye/mouth boxes inside them)
    closeup_heads = [
        (0.3839, 0.1785, 0.5403, 0.2860, 0.60),  # eye fragment inside top face
        (0.2396, 0.3096, 0.4124, 0.4454, 0.34),  # mouth fragment inside top face
    ]
    closeup_yunet = [
        (0.2670, 0.1550, 0.7740, 0.4480, 0.88),  # top full face
        (0.2610, 0.3480, 0.7960, 0.7390, 0.81),  # bottom full face
    ]
    closeup_fused = _fuse_head_and_yunet_boxes(closeup_heads, closeup_yunet)
    assert len(closeup_fused) == 2
    assert all(b[4] >= 0.81 for b in closeup_fused)

    # Hands/sleeves/blank negative frame returns 0 detections in crowd mode
    import cv2

    blank_jpeg = _encode_blank_jpeg(640, 400)
    neg_res = vision_pipeline.detect_still_image(blank_jpeg, mode="crowd")
    assert neg_res.is_genuine_ai is True
    assert neg_res.count == 0

    # Verify switching back to standard cleanly unloads both crowd_model and _yunet_detector
    std_res = vision_pipeline.detect_still_image(blank_jpeg, mode="standard")
    assert std_res.is_genuine_ai is True
    assert vision_pipeline.crowd_model is None
    assert vision_pipeline._yunet_detector is None

