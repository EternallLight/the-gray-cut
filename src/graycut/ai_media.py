from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import numpy as np

from .broll_effects import EDGE_S, conform_transform
from .broll_inset import display_size
from .broll_timeline import HIGHLIGHT_PAD, HIGHLIGHT_PAD_LEAST
from .cancel import CancelToken
from .ingest import AUDIO_TIMING_FILTER, audio_input
from .timeutil import frames

MAX_IMAGES, MIN_FPS, MAX_FPS = 12, 0.05, 10
SEEK_GAP_S = 2.0


def _number(value, minimum, maximum, name):
    if type(value) not in (float, int) or not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return float(value)


def inspect_frames(asset, start, end, directory, cancel=None, *, fps=1.0, crop=None, uncropped_width=1280, boxes=(),
                   cache=None):
    start = _number(start, 0, asset.duration_s, "Frame start")
    end = _number(end, start, asset.duration_s, "Frame end")
    fps = _number(fps, MIN_FPS, MAX_FPS, "Sampling rate")
    cancel = cancel or CancelToken()
    filters = []
    if crop is not None:
        shape = "Crop must be [x, y, width, height] as fractions of the frame"
        if not isinstance(crop, list) or len(crop) != 4:
            raise ValueError(shape)
        x, y, width, height = [_number(v, 0, 1, f"{shape}; each value") for v in crop]
        if width <= 0 or height <= 0 or x + width > 1 or y + height > 1:
            raise ValueError(f"{shape}, with positive width and height and x + width and y + height at most 1")
        filters.append(f"crop=iw*{width}:ih*{height}:iw*{x}:ih*{y}")
    scale = 1280 if crop else uncropped_width
    filters.append(f"scale='min({scale},iw)':-2")
    cx, cy, cw, ch = crop or (0, 0, 1, 1)
    filters += [f"drawbox=x=iw*{(x - cx) / cw}:y=ih*{(y - cy) / ch}:w=iw*{w / cw}:h=ih*{h / ch}:color=yellow:t=3"
                for x, y, w, h in boxes]
    count = min(MAX_IMAGES, max(1, math.ceil((end - start) * fps)))
    timestamps = [min(start + index / fps, max(0, asset.duration_s - 0.001)) for index in range(count)]
    root, shared = Path(directory) / "frames", Path(cache or directory) / "frames"
    root.mkdir(parents=True, exist_ok=True)
    shared.mkdir(parents=True, exist_ok=True)
    key = [crop, scale, *([boxes] if boxes else [])]
    identities = [hashlib.sha256(json.dumps([asset.sha256, t, *key]).encode()).hexdigest() for t in timestamps]
    missing = [(t, i) for t, i in zip(timestamps, identities) if not (shared / f"{i}.jpg").exists()]
    runs = []
    for sample in missing:
        if not runs or sample[0] - runs[-1][-1][0] > SEEK_GAP_S:
            runs.append([])
        runs[-1].append(sample)
    cancel.check()
    for run in runs:
        _extract(asset, run, filters, shared, root, cancel)
    content, inspected = [], []
    for timestamp, identity in zip(timestamps, identities):
        path = shared / f"{identity}.jpg"
        if not path.exists():
            path = root / path.name
        elif not (root / path.name).exists():
            _link(path, root / path.name)
        inspected.append({"asset_id": asset.id, "time": timestamp, "crop": crop, "image_id": identity})
        content.extend([{"type": "text", "text": f"Source {asset.id}, {timestamp:.3f} seconds"},
                        {"type": "image", "mimeType": "image/jpeg",
                         "data": base64.b64encode(path.read_bytes()).decode()}])
    next_start = start + count / fps
    return {"content": content, "inspected": inspected,
            "next_start": next_start if next_start < end else None}


def _link(source, target):
    try:
        os.link(source, target)
    except FileExistsError:
        pass
    except OSError:
        shutil.copyfile(source, target)


def _extract(asset, samples, filters, shared, private, cancel):
    first = samples[0][0]
    with tempfile.TemporaryDirectory(dir=shared) as temporary:
        graph = [f"[0:v]tpad=stop_mode=clone:stop=-1,split={len(samples)}" + "".join(f"[s{n}]" for n in range(len(samples)))]
        outputs = []
        for n, (timestamp, _) in enumerate(samples):
            graph.append(f"[s{n}]trim=start={timestamp - first},trim=end_frame=1,{','.join(filters)}[o{n}]")
            outputs += ["-map", f"[o{n}]", "-frames:v", "1", "-q:v", "3", f"{temporary}/{n}.jpg"]
        with open(asset.path, "rb") as source, tempfile.TemporaryFile() as errors:
            try:
                cancel.run(["ffmpeg", "-v", "error", "-ss", str(first), "-noaccurate_seek", "-i", f"/dev/fd/{source.fileno()}",
                            "-filter_complex", ";".join(graph), *outputs], pass_fds=(source.fileno(),), stderr=errors)
            except subprocess.CalledProcessError as exc:
                errors.seek(0)
                lines = errors.read().decode(errors="replace").strip().splitlines()
                raise RuntimeError(f"Could not extract frames: {lines[-1] if lines else 'ffmpeg failed'}") from exc
            stat = os.fstat(source.fileno())
        root = shared if (stat.st_size, stat.st_mtime) == (asset.size, asset.mtime) else private
        for n, (_, identity) in enumerate(samples):
            Path(temporary, f"{n}.jpg").replace(root / f"{identity}.jpg")


def region_change(asset, rect, start, end, cancel=None, *, rate=4, limit=40, drift=0.18, tolerance=0.03):
    cancel = cancel or CancelToken()
    count = min(limit, max(2, math.ceil((end - start) * rate)))
    (x, y, w, h), (dw, dh) = rect, display_size(asset)
    shrink = min(1, 256 / max(w * dw, h * dh))
    width, height = max(2, round(w * dw * shrink)), max(2, round(h * dh * shrink))
    with tempfile.TemporaryFile() as output:
        cancel.run(["ffmpeg", "-v", "error", "-ss", str(start), "-t", str(end - start), "-i", asset.path, "-vf",
                    f"fps={count / (end - start)},crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale={width}:{height},format=gray",
                    "-f", "rawvideo", "pipe:1"], stdout=output)
        output.seek(0)
        samples = np.frombuffer(output.read(), np.uint8).reshape((-1, height, width)).astype(np.int16)
    first, reach = samples[0], round(drift * height)

    def changed(sample, shift):
        a, b = (first[shift:], sample[:height - shift]) if shift >= 0 else (first[:shift], sample[-shift:])
        return np.mean(np.abs(a - b) > 40)

    for index, sample in enumerate(samples[1:], 1):
        if min(changed(sample, shift) for shift in range(-reach, reach + 1)) > tolerance:
            return start + index * (end - start) / count
    return None


def _join_marks(marks, gap):
    at = np.flatnonzero(marks)
    for a, b in zip(at, at[1:]):
        if 1 < b - a <= gap:
            marks[a:b] = True
    return marks


def _join_dots(marks, most):
    runs = np.flatnonzero(np.diff(np.pad(marks.astype(int), 1))).reshape(-1, 2)
    limit = min(most, np.diff(runs).max(initial=0) / 4)
    for start, stop in runs:
        above = start - runs[runs[:, 1] < start, 1].max(initial=-10_000)
        below = runs[runs[:, 0] > stop, 0].min(initial=10_000) - stop
        if stop - start <= limit and min(above, below) <= limit:
            marks[slice(start - above, start) if above < below else slice(stop, stop + below)] = True
    return marks


def _fit_edge(marks, edge, gap, reach, nearest):
    marked, blank = np.flatnonzero(marks), np.flatnonzero(~marks)
    start, stop = blank[blank < edge].max(initial=-1) + 1, blank[blank >= edge].min(initial=len(marks))
    if start < edge < stop:
        inward = stop - edge <= reach / 2
        if inward and nearest and stop - edge < edge - start:
            edge = stop
        elif edge - start <= reach:
            edge = start
        elif inward:
            edge = stop
        else:
            return edge, 0
    if edge - marked[marked < edge].max(initial=-10_000) <= gap:
        edge = marked[marked >= edge].min(initial=len(marks))
    return edge, edge - 1 - marked[marked < edge].max(initial=-10_000)


def _fit_span(marks, low, high, gap, reach, nearest=False):
    low, before = _fit_edge(marks, low, gap, reach, nearest)
    high, after = _fit_edge(marks[::-1], len(marks) - high, gap, reach, nearest)
    return low, len(marks) - high, min(before, after)


def _background(pixels):
    return np.bincount(pixels.ravel()).argmax()


def fit_text_box(frame, box, scale):
    x0, y0, x1, y1 = box
    if x0 >= x1 or y0 >= y1:
        return None
    reach = (y1 - y0) / 2
    margin_x, margin_y = (math.ceil(reach + 2 * pad / scale) for pad in HIGHLIGHT_PAD)
    left, top = max(0, x0 - margin_x), max(0, y0 - margin_y)
    view = frame[top:y1 + margin_y, left:x1 + margin_x].astype(np.int16)
    x0, y0, x1, y1 = x0 - left, y0 - top, x1 - left, y1 - top
    same = (np.abs(view[y0:y1] - _background(view[y0:y1, x0:x1])) <= 30).mean(axis=0) > 0.5
    same[x0:x1] = True
    same = _join_marks(same, reach)
    ink = np.abs(view - np.array([[_background(row)] for row in view[:, same]])) > 30
    # Panel borders run through every row and would hide the gaps.
    ink[:, same & (ink.mean(axis=0) > 0.9)] = False
    if not ink[y0:y1, x0:x1].any():
        return None
    least_x, least_y = (pad / scale for pad in HIGHLIGHT_PAD_LEAST)
    rows = _join_dots(_join_marks(ink[:, same].any(axis=1), least_y), 14 / scale)
    y0, y1, gap_y = _fit_span(rows, y0, y1, 2 * least_y, reach, nearest=True)
    if y0 >= y1 or not gap_y:
        return None
    view, ink = view[y0:y1], ink[y0:y1]
    for part in filter(np.any, (same, ~same)):
        ink[:, part] &= np.abs(view[:, part] - _background(view[:, part])) > 30
    line = np.diff(np.flatnonzero(~np.pad(ink.any(axis=1), 1))).max()
    word = max(least_x, line / 4)
    x0, x1, gap_x = _fit_span(_join_marks(ink.any(axis=0), word), x0, x1, max(word, 2 * least_x), reach)
    if x0 >= x1:
        return None
    pad = [round(float(min(max(gap * scale / 2, low), high)), 2)
           for gap, low, high in zip((gap_x, gap_y), HIGHLIGHT_PAD_LEAST, HIGHLIGHT_PAD)]
    return [int(x0 + left), int(y0 + top), int(x1 + left), int(y1 + top)], pad


def fit_highlight(effect, placed, clip, asset, sequence, cancel=None):
    own = next(p for p in placed if p.effect_id == effect["id"])
    at = clip.source_in_s + ((own.start_s + own.end_s) / 2 - clip.start_frame / 30) * clip.speed
    dw, dh = size = display_size(asset)
    with tempfile.TemporaryFile() as output:
        try:
            (cancel or CancelToken()).run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", asset.path, "-frames:v", "1",
                                           "-vf", f"scale={dw}:{dh},format=gray", "-f", "rawvideo", "pipe:1"], stdout=output)
        except subprocess.CalledProcessError:
            return effect
        output.seek(0)
        frame = np.frombuffer(output.read(), np.uint8)
    if frame.size != dw * dh:
        return effect
    x, y, w, h = effect["rect"]
    box = [round(x * dw), round(y * dh), round((x + w) * dw), round((y + h) * dh)]
    fitted = fit_text_box(frame.reshape(dh, dw), box, conform_transform(size, sequence).scale * 2160 / sequence[1])
    if fitted is None:
        return effect
    (x0, y0, x1, y1), pad = fitted
    if [x0, y0, x1, y1] == box:
        return {**effect, "pad": pad}
    zoom = next((p.rect for p in placed if p.kind == "zoom" and p.start_s + EDGE_S < own.end_s
                 and own.start_s + EDGE_S < p.end_s), (0, 0, 1, 1))
    x0, y0 = max(x0 / dw, zoom[0]), max(y0 / dh, zoom[1])
    x1, y1 = min(x1 / dw, zoom[0] + zoom[2]), min(y1 / dh, zoom[1] + zoom[3])
    return {**effect, "rect": [x0, y0, x1 - x0, y1 - y0], "pad": pad}


def _energy(asset, start, end, cancel):
    if not asset.has_audio:
        return np.zeros((max(1, math.ceil((end - start) * 100)), 1)), 0.01
    if not 1 <= asset.audio_channels <= 8 or not 8000 <= asset.audio_sample_rate <= 192000:
        raise ValueError("Unsupported audio channel count or sample rate for boundary inspection")
    with tempfile.TemporaryFile() as output:
        cancel.run(["ffmpeg", "-v", "error", "-ss", str(start), "-noaccurate_seek", *audio_input(asset.path, cancel),
                    "-t", str(end - start), "-map", "0:a:0", "-vn", "-f", "f32le",
                    "-af", f"atrim=start={start},asetpts=PTS-{start}/TB,{AUDIO_TIMING_FILTER}",
                    "-c:a", "pcm_f32le", "pipe:1"], stdout=output)
        output.seek(0)
        samples = np.frombuffer(output.read(), dtype="<f4")
    if not len(samples) or len(samples) % asset.audio_channels:
        raise ValueError("Could not decode per-channel source audio")
    samples = samples.reshape((-1, asset.audio_channels))
    size = max(1, round(asset.audio_sample_rate * 0.01))
    chunks = [samples[index:index + size] for index in range(0, len(samples), size)]
    return np.array([np.sqrt(np.mean(chunk.astype(float) ** 2, axis=0)) for chunk in chunks]), size / asset.audio_sample_rate


def boundary_evidence(asset, words, regions, timestamp, cancel=None, *, radius=1.5,
                      timebase=30, fade_frames=3, max_quiet_db=-42, noise_margin_db=6):
    timestamp = _number(timestamp, 0, asset.duration_s, "Boundary time")
    radius = _number(radius, 0.3, 4.0, "Boundary neighborhood")
    cancel = cancel or CancelToken()
    start, end = max(0, timestamp - radius), min(asset.duration_s, timestamp + radius)
    energy, step = _energy(asset, start, end, cancel)
    return assess_boundary(asset.duration_s, words, regions, timestamp, start, energy, step,
                           timebase=timebase, fade_frames=fade_frames,
                           max_quiet_db=max_quiet_db, noise_margin_db=noise_margin_db)


def assess_boundary(duration, words, regions, timestamp, start, energy, step, *,
                    timebase=30, fade_frames=3, max_quiet_db=-42, noise_margin_db=6):
    if energy.ndim != 2 or not len(energy) or not np.isfinite(energy).all():
        raise ValueError("Invalid per-channel energy evidence")
    floor = np.quantile(energy, 0.1, axis=0)
    threshold = np.minimum(10 ** (max_quiet_db / 20),
                           np.maximum(10 ** (-70 / 20), floor * 10 ** (noise_margin_db / 20)))
    quiet = np.all(energy <= threshold, axis=1)
    handle = (fade_frames + 1) / timebase + 0.02
    end = min(duration, start + len(energy) * step)

    def safe(at):
        lo, hi = at - handle, at + handle
        if lo < start or hi > end:
            return False
        if any(w.start < hi and w.end > lo for w in words):
            return False
        if any(a < hi and b > lo for a, b in regions):
            return False
        left, right = math.floor((lo - start) / step), math.ceil((hi - start) / step)
        return bool(np.all(quiet[left:right]))

    snapped = frames(timestamp, timebase) / timebase
    candidates = [frame / timebase for frame in range(math.ceil(start * timebase), math.floor(end * timebase) + 1)
                  if safe(frame / timebase)]
    candidates.sort(key=lambda at: abs(at - timestamp))
    envelope = [[round(start + index * step, 4),
                 *[round(float(20 * np.log10(max(value, 1e-8))), 1) for value in row]]
                for index, row in enumerate(energy)]
    source_edge = timestamp <= 1e-8 or abs(timestamp - duration) <= 1 / timebase
    return {"requested": timestamp, "snapped": snapped, "safe": safe(snapped),
            "source_edge": source_edge,
            "limitation": "Source-file edge requires playback review" if source_edge else None,
            "quiet_handle_seconds": handle, "measurement_step_seconds": step,
            "channel_threshold_db": [round(float(20 * np.log10(value)), 1) for value in threshold],
            "candidate_boundaries": candidates[:24], "candidate_count": len(candidates),
            "envelope_db": envelope,
            "words": [{"id": w.idx, "start": w.start, "end": w.end, "text": w.text.strip()}
                      for w in words if w.end > start and w.start < end],
            "speech_regions": [[a, b] for a, b in regions if b > start and a < end]}
