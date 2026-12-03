"""X-ray detection viewer BFF: advance → infer → boxes for the SPA."""

from __future__ import annotations

import os
import random
import sys
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.infer_client import (  # noqa: E402
    build_headers,
    output_tensor,
    post_infer,
    resolve_imgsz,
)
from src.yolo_decode import decode_yolo_output  # noqa: E402

IMAGES_DIR = Path(
    os.environ.get("VIEWER_IMAGES_DIR", str(REPO_ROOT / "viewer" / "data" / "images"))
).resolve()
STATIC_DIR = Path(
    os.environ.get("VIEWER_STATIC_DIR", str(REPO_ROOT / "viewer" / "frontend" / "dist"))
).resolve()

INFERENCE_ENDPOINT = os.environ.get(
    "INFERENCE_ENDPOINT",
    "http://xray-detector-predictor.object-detection-xray.svc.cluster.local",
).rstrip("/")
MODEL_NAME = os.environ.get("INFERENCE_SERVICE_NAME", "xray-detector")
DETECT_CONF = float(os.environ.get("DETECT_CONF", "0.25"))
DETECT_IOU = float(os.environ.get("DETECT_IOU", "0.45"))
# Optional: skip frames with zero boxes (off by default — with a weak baseline
# this would infer the whole catalog and always land on the same last image).
ADVANCE_SKIP_EMPTY = os.environ.get("ADVANCE_SKIP_EMPTY", "0").lower() in {
    "1",
    "true",
    "yes",
}
ADVANCE_SKIP_EMPTY_MAX = max(1, int(os.environ.get("ADVANCE_SKIP_EMPTY_MAX", "5")))
CLASS_NAMES = [
    n.strip()
    for n in os.environ.get("DETECT_CLASS_NAMES", "0,1,2,3,4").split(",")
    if n.strip()
]
_IMGSZ_OVERRIDE = int(os.environ["INFER_IMGSZ"]) if os.environ.get("INFER_IMGSZ") else None

app = FastAPI(title="xray-viewer", version="0.1.0")

_cursor = 0
_catalog: list[str] = []
_cached_imgsz: Optional[int] = None


def _refresh_catalog() -> list[str]:
    global _catalog
    if not IMAGES_DIR.is_dir():
        _catalog = []
        return _catalog
    files = sorted(
        p.name
        for p in IMAGES_DIR.iterdir()
        if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
    )
    # Shuffle so TP/FP/TN/FN don't clump by filename; stable seed for demos.
    seed = os.environ.get("CATALOG_SHUFFLE_SEED", "42")
    rng = random.Random(seed)
    rng.shuffle(files)
    _catalog = files
    return _catalog


def _safe_image_path(image_id: str) -> Path:
    if "/" in image_id or "\\" in image_id or ".." in image_id:
        raise HTTPException(status_code=400, detail="invalid image id")
    path = (IMAGES_DIR / image_id).resolve()
    if not str(path).startswith(str(IMAGES_DIR)) or not path.is_file():
        raise HTTPException(status_code=404, detail="image not found")
    return path


def _next_image_id() -> str:
    global _cursor
    catalog = _catalog or _refresh_catalog()
    if not catalog:
        raise HTTPException(status_code=503, detail="no curated images available")
    image_id = catalog[_cursor % len(catalog)]
    _cursor = (_cursor + 1) % len(catalog)
    return image_id


def _resolve_imgsz(headers: dict[str, str]) -> int:
    global _cached_imgsz
    if _IMGSZ_OVERRIDE is not None:
        return _IMGSZ_OVERRIDE
    if _cached_imgsz is not None:
        return _cached_imgsz
    try:
        _cached_imgsz = resolve_imgsz(INFERENCE_ENDPOINT, MODEL_NAME, headers, None)
    except Exception:
        _cached_imgsz = 640
    return _cached_imgsz


class UserBox(BaseModel):
    """Normalized annotation box from the SPA (ignored for advance behavior in v1)."""

    x: float
    y: float
    w: float
    h: float


class AdvanceRequest(BaseModel):
    vote: Optional[Literal["green", "red"]] = None
    box: Optional[UserBox] = None


class Detection(BaseModel):
    x: float
    y: float
    w: float
    h: float
    score: float
    classId: int
    label: str


class AdvanceResponse(BaseModel):
    id: str
    imageUrl: str
    imgsz: int
    detections: list[Detection] = Field(default_factory=list)
    vote: Optional[str] = None


@app.on_event("startup")
def _startup() -> None:
    _refresh_catalog()


@app.get("/api/health")
def health() -> dict:
    return {
        "ok": True,
        "images": len(_catalog or _refresh_catalog()),
        "endpoint": INFERENCE_ENDPOINT,
        "model": MODEL_NAME,
    }


@app.get("/api/images/{image_id}")
def get_image(image_id: str) -> FileResponse:
    path = _safe_image_path(image_id)
    media = "image/jpeg" if path.suffix.lower() in {".jpg", ".jpeg"} else "image/png"
    return FileResponse(path, media_type=media)


def _infer_detections(path: Path, headers: dict[str, str], imgsz: int):
    """Run KServe infer + NMS; return (imgsz_used, detections)."""
    global _cached_imgsz
    imgsz_used, resp_json = post_infer(
        INFERENCE_ENDPOINT, MODEL_NAME, path, imgsz, headers=headers
    )
    if imgsz_used != imgsz:
        _cached_imgsz = imgsz_used
        imgsz = imgsz_used
    tensor = output_tensor(resp_json)
    detections = decode_yolo_output(
        tensor,
        imgsz=imgsz,
        conf_thresh=DETECT_CONF,
        iou_thresh=DETECT_IOU,
        class_names=CLASS_NAMES,
    )
    return imgsz, detections


@app.post("/api/advance", response_model=AdvanceResponse)
def advance(body: AdvanceRequest | None = None) -> AdvanceResponse:
    """Pick next image, run KServe infer + NMS, return image URL and boxes."""
    vote = body.vote if body else None
    headers = build_headers()
    imgsz = _resolve_imgsz(headers)
    catalog = _catalog or _refresh_catalog()
    attempts = (
        min(ADVANCE_SKIP_EMPTY_MAX, max(1, len(catalog)))
        if ADVANCE_SKIP_EMPTY
        else 1
    )
    last_id = ""
    last_dets: list[dict] = []
    try:
        for _ in range(attempts):
            image_id = _next_image_id()
            path = _safe_image_path(image_id)
            imgsz, detections = _infer_detections(path, headers, imgsz)
            last_id, last_dets = image_id, detections
            if detections or not ADVANCE_SKIP_EMPTY:
                break
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"infer failed: {exc}") from exc

    return AdvanceResponse(
        id=last_id,
        imageUrl=f"/api/images/{last_id}",
        imgsz=imgsz,
        detections=[Detection(**d) for d in last_dets],
        vote=vote,
    )


# SPA last so /api wins.
if STATIC_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="spa")
