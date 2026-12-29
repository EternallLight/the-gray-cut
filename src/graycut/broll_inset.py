from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from .broll_timeline import OverlayClip
from .models import Asset, EditSegment
from .store import atomic_write, load_json
from .timeutil import snap

SCHEMA_VERSION = 1
ASPECT = 3 / 4
CARD_WIDTH_FRACTION = 260 / 1920
MIN_FACE_CONFIDENCE = 0.30
XML_INSET_WARNINGS = (
    "Later V1 timing edits in Premiere do not update the independent inset. Finish V1 timing in the app, then export XML again.",
)


class InsetError(ValueError):
    pass


@dataclass(frozen=True)
class CropRect:
    x: float
    y: float
    width: float
    height: float

    def wire(self) -> dict:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


@dataclass(frozen=True)
class InsetFraming:
    sha256: str
    status: str
    display_width: int
    display_height: int
    crop: CropRect | None


@dataclass(frozen=True)
class InsetAppearance:
    appearance_id: str
    start_frame: int
    duration_frames: int

    @property
    def end_frame(self) -> int:
        return self.start_frame + self.duration_frames


@dataclass(frozen=True)
class InsetSourceInfo:
    asset_id: str
    filename: str
    path: str
    sha256: str
    duration_s: float
    display_width: int
    display_height: int
    sample_times: list[float]
    status: str
    error: str | None


def display_size(asset: Asset) -> tuple[int, int]:
    return (asset.height, asset.width) if asset.rotation % 180 == 90 else (asset.width, asset.height)


def _source_error(asset: Asset) -> str | None:
    from .render import SourceChangedError, _verify_sources
    if not Path(asset.path).is_file():
        return "Source is missing"
    try:
        _verify_sources([asset])
    except (SourceChangedError, OSError) as exc:
        return str(exc)
    return None


def card_size(width: int, height: int) -> tuple[int, int]:
    del height
    card_w = max(2, round(width * CARD_WIDTH_FRACTION))
    return card_w, max(2, card_w * 4 // 3)


def card_box(width: int, height: int) -> tuple[float, float, int, int]:
    card_w, card_h = card_size(width, height)
    return width * 0.95 - card_w, height * 0.95 - card_h, card_w, card_h


def _finite(value) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _validate_crop(crop: CropRect, display_width: int, display_height: int) -> None:
    if not all(_finite(v) for v in (crop.x, crop.y, crop.width, crop.height)):
        raise InsetError("Inset framing contains invalid geometry")
    if not (0 <= crop.x <= 1 and 0 <= crop.y <= 1 and 0 < crop.width <= 1 and 0 < crop.height <= 1):
        raise InsetError("Inset framing lies outside the source frame")
    if crop.x + crop.width > 1.000001 or crop.y + crop.height > 1.000001:
        raise InsetError("Inset framing lies outside the source frame")
    if display_width <= 0 or display_height <= 0:
        raise InsetError("Inset framing has invalid display dimensions")
    actual = crop.width * display_width / (crop.height * display_height)
    if abs(actual - ASPECT) > 0.02:
        raise InsetError("Inset framing is not 3:4")


def _decode_record(sha: str, data) -> InsetFraming:
    if not isinstance(data, dict) or data.get("status") not in {"ready", "no_inset"}:
        raise InsetError("Invalid inset framing status")
    width, height = data.get("display_width"), data.get("display_height")
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise InsetError("Invalid inset display dimensions")
    if data["status"] == "no_inset":
        if data.get("crop") is not None:
            raise InsetError("No-inset framing cannot carry a crop")
        return InsetFraming(sha, "no_inset", width, height, None)
    raw = data.get("crop")
    if not isinstance(raw, dict) or set(raw) != {"x", "y", "width", "height"}:
        raise InsetError("Invalid inset crop")
    crop = CropRect(raw["x"], raw["y"], raw["width"], raw["height"])
    _validate_crop(crop, width, height)
    return InsetFraming(sha, "ready", width, height, crop)


def load_framings(project: str, warnings: list[str] | None = None) -> dict[str, InsetFraming]:
    path = Path(project) / "insets.json"
    data = load_json(path, default=None, warnings=warnings)
    if data is None:
        return {}
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION or not isinstance(data.get("sources"), dict):
        if warnings is not None:
            warnings.append("Ignored invalid insets.json; inset framing will need preparation again")
        return {}
    out: dict[str, InsetFraming] = {}
    for sha, item in data["sources"].items():
        try:
            if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
                raise InsetError("Invalid inset source identity")
            out[sha] = _decode_record(sha, item)
        except (InsetError, KeyError, TypeError, ValueError):
            if warnings is not None:
                warnings.append("Ignored invalid saved inset framing; prepare inset framing again")
    return out


def _save_framing(project: str, framing: InsetFraming) -> None:
    path = Path(project) / "insets.json"
    current = load_framings(project)
    current[framing.sha256] = framing
    sources = {}
    for sha in sorted(current):
        item = current[sha]
        sources[sha] = {"status": item.status, "display_width": item.display_width,
                        "display_height": item.display_height,
                        "crop": item.crop.wire() if item.crop is not None else None}
    atomic_write(path, {"schema_version": SCHEMA_VERSION, "sources": sources})


def _sample_times(ranges: list[tuple[float, float]], limit: int = 8) -> list[float]:
    merged: list[tuple[float, float]] = []
    for lo, hi in sorted(ranges):
        if hi <= lo:
            continue
        if merged and lo <= merged[-1][1] + 1e-6:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    candidates = []
    for lo, hi in merged:
        if hi - lo < 1e-4:
            continue
        for fraction in (0.2, 0.5, 0.8):
            candidates.append(lo + (hi - lo) * fraction)
    if len(candidates) > limit:
        step = (len(candidates) - 1) / (limit - 1)
        candidates = [candidates[round(i * step)] for i in range(limit)]
    return sorted({round(t, 6) for t in candidates})


def _v1_ranges(segments: list[EditSegment], timebase: int):
    cursor = 0
    out = []
    for seg in segments:
        in_f, out_f = snap(seg.source_in_s, seg.source_out_s, timebase)
        start = getattr(seg, 'timeline_start_frame', cursor)
        cursor = start + out_f - in_f
        out.append((seg, start, cursor))
    return out


def _inset_overlays(overlays: list[OverlayClip]) -> list[OverlayClip]:
    return [clip for clip in overlays if clip.visible and clip.talking_head]


def inset_sources(project: str, segments: list[EditSegment],
                  assets: dict[str, Asset], timebase: int) -> dict:
    framings = load_framings(project)
    sources = []
    for asset_id in {seg.asset_id for seg in segments if seg.kind != "external"}:
        source_ranges = [(lo / timebase, hi / timebase)
                         for seg in segments if seg.asset_id == asset_id and seg.kind in {'speech', 'source'}
                         for lo, hi in [snap(seg.source_in_s, seg.source_out_s, timebase)]]
        asset = assets.get(asset_id)
        if asset is None:
            continue
        source_error = _source_error(asset)
        if source_error:
            sources.append(InsetSourceInfo(asset_id, asset.filename, asset.path, asset.sha256,
                                           asset.duration_s, *display_size(asset),
                                           _sample_times(source_ranges), "unprepared",
                                           source_error).__dict__)
            continue
        width, height = display_size(asset)
        framing = framings.get(asset.sha256)
        status, error = "unprepared", None
        if framing is not None:
            if (framing.display_width, framing.display_height) != (width, height):
                error = "Saved inset framing is stale; prepare again"
            else:
                status = framing.status
        sources.append(InsetSourceInfo(asset_id, asset.filename, asset.path, asset.sha256,
                                       asset.duration_s, width, height,
                                       _sample_times(source_ranges), status, error).__dict__)
    sources.sort(key=lambda item: (item["filename"], item["asset_id"]))
    return {"sources": sources,
            "warnings": [f"Inset omitted for {item['filename']}: {item['error']}"
                         for item in sources if item["error"]]}


def _faces(samples) -> list[tuple[float, float, float, float]]:
    if not isinstance(samples, list):
        raise InsetError("Inset samples must be a list")
    faces = []
    for sample in samples:
        if not isinstance(sample, dict) or not isinstance(sample.get("faces", []), list):
            raise InsetError("Invalid inset sample")
        best = None
        for face in sample.get("faces", []):
            if not isinstance(face, dict):
                raise InsetError("Invalid inset face")
            try:
                x, y, width, height = (float(face[key]) for key in ("x", "y", "width", "height"))
                confidence = float(face.get("confidence", 1))
            except (KeyError, TypeError, ValueError) as exc:
                raise InsetError("Invalid inset face geometry") from exc
            if not all(_finite(v) for v in (x, y, width, height, confidence)):
                raise InsetError("Invalid inset face geometry")
            if not (0 <= x <= 1 and 0 <= y <= 1 and 0 < width <= 1 and 0 < height <= 1
                    and x + width <= 1.000001 and y + height <= 1.000001):
                raise InsetError("Inset face lies outside the source frame")
            if confidence < MIN_FACE_CONFIDENCE:
                continue
            if best is None or width * height > best[2] * best[3]:
                best = (x, y, width, height)
        if best is not None:
            x, y, width, height = best
            faces.append((x + width / 2, y + height / 2, width, height))
    return faces


def compute_crop(samples, display_width: int, display_height: int) -> CropRect | None:
    if display_width <= 0 or display_height <= 0:
        raise InsetError("Invalid source display dimensions")
    faces = _faces(samples)
    if not faces:
        return None
    centers_x = [face[0] for face in faces]
    centers_y = [face[1] for face in faces]
    widths = [face[2] for face in faces]
    heights = [face[3] for face in faces]
    median_x, median_y = median(centers_x), median(centers_y)
    median_w, median_h = median(widths), median(heights)
    mad_x = median(abs(value - median_x) for value in centers_x)
    mad_y = median(abs(value - median_y) for value in centers_y)
    kept = [face for face in faces
            if abs(face[0] - median_x) <= max(0.06, 4 * mad_x)
            and abs(face[1] - median_y) <= max(0.08, 4 * mad_y)
            and 0.5 <= face[2] / median_w <= 2
            and 0.5 <= face[3] / median_h <= 2]
    if not kept:
        kept = faces
    face_x = median(face[0] for face in kept)
    face_y = median(face[1] for face in kept)
    face_top = min(face[1] - face[3] / 2 for face in kept)
    face_h = median(face[3] for face in kept)
    max_h = display_width / (ASPECT * display_height)
    crop_h = min(1.0, max(0.2, max_h), max(0.2, 2.7 * face_h))
    crop_w = ASPECT * crop_h * display_height / display_width
    if crop_w > 1:
        crop_h = display_width / (ASPECT * display_height)
        crop_w = 1.0
    x = min(max(0.0, face_x - crop_w / 2), 1 - crop_w)
    desired_top = face_y - 0.45 * crop_h
    top = min(desired_top, face_top - 0.06 * crop_h)
    y = min(max(0.0, top), 1 - crop_h)
    crop = CropRect(round(x, 6), round(y, 6), round(crop_w, 6), round(crop_h, 6))
    _validate_crop(crop, display_width, display_height)
    return crop


def analyze_source(project: str, asset: Asset, samples, display_width: int, display_height: int) -> InsetSourceInfo:
    if type(display_width) is not int or type(display_height) is not int:
        raise InsetError("Framing display dimensions must be whole pixels")
    source_error = _source_error(asset)
    if source_error:
        raise InsetError(source_error)
    expected = display_size(asset)
    if (display_width, display_height) != expected:
        raise InsetError("Framing samples do not match the source display size")
    if not isinstance(samples, list) or not samples or len(samples) > 64:
        raise InsetError("Inset samples must be a bounded list")
    for sample in samples:
        if not isinstance(sample, dict) or not _finite(sample.get("time")):
            raise InsetError("Invalid inset sample time")
        if not 0 <= sample["time"] <= asset.duration_s + 0.1:
            raise InsetError("Inset sample lies outside the source")
    crop = compute_crop(samples, display_width, display_height)
    framing = InsetFraming(asset.sha256, "ready" if crop is not None else "no_inset",
                           display_width, display_height, crop)
    _save_framing(project, framing)
    return InsetSourceInfo(asset.id, asset.filename, asset.path, asset.sha256, asset.duration_s,
                           display_width, display_height, [], framing.status, None)


def inset_appearances(project: str, segments: list[EditSegment], overlays: list[OverlayClip],
                      assets: dict[str, Asset], timebase: int, *, layout=None) -> tuple[list[InsetAppearance], dict[str, dict], list[str]]:
    from .broll_run import load_settings
    graphics = [(c.start_frame, c.end_frame) for c in overlays if c.visible and c.kind == 'motion_graphics']
    screens = [(c.start_frame, c.end_frame) for c in _inset_overlays(overlays)]
    pictures = [(s.asset_id, s.kind, lo, hi) for s, lo, hi in _v1_ranges(segments, timebase)]
    if layout is not None:
        visible_tracks = {t['id'] for t in layout['tracks'] if t['kind'] == 'video' and t['visible']}
        clips = [c for c in layout['clips'] if c['kind'] == 'video' and c['track_id'] in visible_tracks
                 and c['visible'] and not c['suppressed']]
        graphics = [(c['start_frame'], c['start_frame']+c['duration_frames']) for c in clips if c['policy'] == 'motion_graphics']
        screens = [(c['start_frame'], c['start_frame']+c['duration_frames']) for c in clips
                   if c['talking_head'] and c['policy'] != 'motion_graphics']
        pictures = [(c['asset_id'], c['policy'], c['start_frame'], c['start_frame']+c['duration_frames'])
                    for c in clips if c['origin_kind'] == 'segment' or c.get('provenance', {}).get('kind') == 'segment']
    if not load_settings(project).get('include_talking_head', True):
        return [], {}, []
    framings = load_framings(project)
    crops: dict[str, dict] = {}
    warnings: list[str] = []
    intervals: list[tuple[int, int]] = []
    omitted: set[str] = set()
    source_errors: dict[str, str | None] = {}
    for asset_id, kind, start, end in pictures:
        if kind == "external":
            continue
        overlaps = [(max(start, lo), min(end, hi)) for lo, hi in screens]
        overlaps = [(lo, hi) for lo, hi in overlaps if hi > lo]
        for graphic_start, graphic_end in graphics:
            overlaps = [(a, b) for lo, hi in overlaps for a, b in
                        ((lo, min(hi, graphic_start)), (max(lo, graphic_end), hi)) if a < b]
        asset = assets.get(asset_id)
        if asset is None:
            continue
        framing = framings.get(asset.sha256)
        if asset.id not in source_errors:
            source_errors[asset.id] = _source_error(asset)
        source_error = source_errors[asset.id]
        valid = (framing is not None and framing.status == "ready" and framing.crop is not None
                 and (framing.display_width, framing.display_height) == display_size(asset)
                 and source_error is None)
        if valid:
            crops[asset_id] = framing.crop.wire()
            intervals.extend(overlaps)
        elif overlaps and asset.id not in omitted:
            omitted.add(asset.id)
            if source_error:
                warnings.append(f"Inset omitted for {asset.filename}: {source_error}")
            elif framing is None:
                warnings.append(f"Inset omitted for {asset.filename}: framing is not prepared")
            elif (framing.display_width, framing.display_height) != display_size(asset):
                warnings.append(f"Inset omitted for {asset.filename}: saved framing is stale")
            elif framing.status == "no_inset":
                warnings.append(f"Inset omitted for {asset.filename}: no face found")
            elif framing.status != "ready":
                warnings.append(f"Inset omitted for {asset.filename}: framing is not prepared")
            else:
                warnings.append(f"Inset omitted for {asset.filename}: saved framing is stale")
    intervals.sort()
    merged: list[list[int]] = []
    for lo, hi in intervals:
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    appearances = [InsetAppearance(f"inset-{lo}-{hi}", lo, hi - lo) for lo, hi in merged]
    return appearances, crops, warnings
