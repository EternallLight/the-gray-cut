from __future__ import annotations

import errno
import hashlib
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .cancel import CancelToken
from .ingest import _probe_data, _read

DAMAGED = "This file is damaged or not finished."
NO_PICTURE = "This file has no picture."
READ_ONLY = "You cannot save in this folder."
KEPT_PICTURES = {"h264": [], "hevc": ["-tag:v", "hvc1"], "prores": []}
KEPT_SOUNDS = {"aac", "alac", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_s16be", "pcm_s24be"}
ALPHA_DECODERS = {"vp8": "libvpx", "vp9": "libvpx-vp9"}
ALPHA_FORMATS = ("yuva", "gbrap", "rgba", "bgra", "argb", "abgr", "ya")
GRID_MS = 1.01
SPARE = 50_000_000
# Measured bits per pixel, rounded up.
HEVC_BITS, PRORES_BITS = 0.15, 6


class ConvertError(ValueError):
    pass


@dataclass
class Source:
    path: Path
    video: dict
    sounds: list[dict]
    duration: float
    rate: Fraction
    shift: float
    fast: bool

    @property
    def alpha(self) -> bool:
        tags = {key.lower(): value for key, value in self.video.get("tags", {}).items()}
        return tags.get("alpha_mode") == "1" or self.video.get("pix_fmt", "").startswith(ALPHA_FORMATS)

    @property
    def slow_rate(self) -> Fraction:
        return min(self.rate, Fraction(60))

    def needed(self, slow: bool) -> int:
        sound = sum(self.duration * int(s.get("sample_rate", 48000)) * int(s.get("channels", 2)) * 2
                    for s in self.sounds if s.get("codec_name") not in KEPT_SOUNDS)
        if self.fast and not slow:
            return int(self.path.stat().st_size + sound)
        pixels = self.video["width"] * self.video["height"] * self.slow_rate * self.duration
        return int(float(pixels) * (PRORES_BITS if self.alpha else HEVC_BITS) / 8 + sound)


def _picture_times(path: Path, stream: dict, whole: bool, cancel) -> tuple[list[float], bool]:
    rows = _read(["ffprobe", "-v", "error", "-select_streams", str(stream["index"]),
                  *([] if whole else ["-read_intervals", "%+60"]),
                  "-show_entries", "packet=pts_time,dts_time", "-of", "csv=p=0", str(path)], cancel).split()
    pairs = [row.split(",") for row in rows]
    shown = all(pair[0] != "N/A" for pair in pairs)
    return sorted(float(value) for pair in pairs if (value := pair[0] if shown else pair[1]) != "N/A"), shown


def _steady(times: list[float], rate: Fraction) -> bool:
    slots = [round((time - times[0]) * rate) for time in times]
    return len(set(slots)) == len(slots) and all(
        abs(time - times[0] - slot / rate) * 1000 <= GRID_MS for time, slot in zip(times, slots))


def _look(path: Path, cancel: CancelToken, whole=False) -> Source:
    try:
        data = _probe_data(path, cancel)
        video = next((s for s in data["streams"] if s["codec_type"] == "video"
                      and not s.get("disposition", {}).get("attached_pic")), None)
        if video is None:
            raise ConvertError(NO_PICTURE if data["streams"] else DAMAGED)
        kind = data["format"]["format_name"].split(",")
        start = max(0, float(data["format"].get("start_time") or 0))
        duration = float(data["format"].get("duration") or 0)
        times, shown = _picture_times(path, video, whole or not duration, cancel)
        if not times or not video.get("width"):
            raise ConvertError(DAMAGED)
    except (subprocess.CalledProcessError, KeyError, TypeError) as exc:
        raise ConvertError(DAMAGED) from exc
    own = Fraction(video["r_frame_rate"].replace("/0", "/1"))
    steady = 0 < own <= 240 and _steady(times, own)
    average = (len(times) - 1) / (times[-1] - times[0]) if times[-1] > times[0] else 30
    # Matroska saves the end time as the length.
    length = duration - (start if "matroska" in kind else 0) if duration else times[-1] - times[0] + 1 / average
    return Source(path=path, video=video, sounds=[s for s in data["streams"] if s["codec_type"] == "audio"],
                  duration=length, rate=own if steady else Fraction(60 if average > 31 else 30),
                  shift=math.ceil((times[0] - start - GRID_MS / 1000) * own) / own - times[0] if steady else -start,
                  fast=steady and shown and video["codec_name"] in KEPT_PICTURES and "avi" not in kind)


def _command(source: Source, slow: bool, mark: str, out: Path) -> list[str]:
    decoder = []
    if source.fast and not slow:
        n, d = source.rate.as_integer_ratio()
        snap = "round({}*TB*%d/%d)*%d/%d/TB_OUT" % (n, d, d, n)
        picture = ["-c:v", "copy", "-bsf:v",
                   f"setts=pts={snap.format('PTS')}:dts={snap.format('DTS')}:duration={d}/{n}/TB_OUT"
                   f":time_base=1/{n if n >= 10000 else n * 512}", *KEPT_PICTURES[source.video["codec_name"]]]
    else:
        filters = f"fps={source.slow_rate},scale=ceil(iw/2)*2:ceil(ih/2)*2"
        if re.search("rgb|bgr|gbr", source.video.get("pix_fmt", "")):
            filters += ":out_color_matrix=bt709"
        if source.alpha:
            name = ALPHA_DECODERS.get(source.video["codec_name"])
            decoder = ["-c:v", name] if name else []
            picture = ["-vf", filters, "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le"]
        else:
            picture = ["-vf", filters, "-c:v", "hevc_videotoolbox", "-q:v", "65", "-g", "60", "-tag:v", "hvc1",
                       "-pix_fmt", "p010le" if "p1" in source.video.get("pix_fmt", "") else "yuv420p"]
    sound = [part for index, stream in enumerate(source.sounds) for part in
             (f"-c:a:{index}", "copy" if stream.get("codec_name") in KEPT_SOUNDS else "pcm_s16le")]
    return ["ffmpeg", "-y", "-v", "error", "-nostdin", "-progress", "pipe:1", "-copyts", "-itsoffset", f"{float(source.shift):.6f}",
            *decoder, "-i", str(source.path), "-map", f"0:{source.video['index']}", "-map", "0:a?", *picture, *sound,
            "-metadata", f"comment={mark}", "-movflags", "+faststart", str(out)]


def _mark(path: Path) -> str:
    size = path.stat().st_size
    with path.open("rb") as file:
        digest = hashlib.sha256(f"{size}".encode() + file.read(1 << 20))
        file.seek(max(0, size - (1 << 20)))
        digest.update(file.read())
    return f"The Gray Cut copy of {digest.hexdigest()}"


def _target(path: Path, mark: str, cancel: CancelToken) -> tuple[Path, str]:
    number = 1
    while True:
        target = path.with_name(f"{path.stem}{'' if number == 1 else f' {number}'}.mov")
        if not os.path.lexists(target):
            return target, ""
        if target != path:
            try:
                found = _probe_data(target, cancel)["format"].get("tags", {}).get("comment", "")
            except (subprocess.CalledProcessError, KeyError):
                found = ""
            if found.startswith(mark):
                return target, found
        number += 1


def _no_space(needed: int) -> str:
    size = f"{math.ceil(needed / 1e9)} GB" if needed > 1e9 else f"{math.ceil(needed / 1e8) * 100} MB"
    return f"Not enough space. You need about {size}."


def plan(paths: list[str], cancel: CancelToken) -> dict:
    files, needed, room = [], {}, {}
    for name in paths:
        path, entry = Path(name), {"path": name, "speed": "refused", "needed": 0, "problem": None}
        files.append(entry)
        try:
            source = _look(path, cancel)
            if _target(path, _mark(path), cancel)[1]:
                entry["speed"] = "fast"
                continue
            if not os.access(path.parent, os.W_OK):
                raise ConvertError(READ_ONLY)
            entry.update(speed="fast" if source.fast else "slow", needed=source.needed(False))
            disk = path.parent.stat().st_dev
            needed[disk] = needed.get(disk, 0) + entry["needed"]
            room[disk] = shutil.disk_usage(path.parent).free
        except ConvertError as exc:
            entry["problem"] = str(exc)
        except OSError as exc:
            entry["problem"] = exc.strerror or str(exc)
    short = [needed[disk] for disk in needed if needed[disk] + SPARE > room[disk]]
    return {"files": files, "problem": _no_space(sum(short)) if short else None}


def _encode(command: list[str], duration: float, cancel: CancelToken, progress) -> str:
    cancel.check()
    errors = deque(maxlen=20)
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace") as proc, cancel.track(proc):
        for line in proc.stdout:
            if found := re.match(r"out_time_us=(\d+)", line):
                progress(min(1, int(found[1]) / 1e6 / duration))
            elif not re.match(r"\w+=", line):
                errors.append(line)
    cancel.check()
    text = "".join(errors)
    if text:
        print(text, file=sys.stderr)
    if "No space left" in text:
        raise OSError(errno.ENOSPC, "No space left on device")
    if proc.returncode:
        raise ConvertError(DAMAGED)
    return text


def run(path: str, cancel: CancelToken, progress=lambda fraction: None, slow=False) -> dict:
    path = Path(path)
    source = _look(path, cancel, whole=True)
    mark = _mark(path)
    target, found = _target(path, mark, cancel)
    if found and not (slow and found.endswith("fast")):
        return {"path": str(target), "made": False}
    slow = slow or not source.fast
    needed, room = source.needed(slow), shutil.disk_usage(path.parent).free
    if needed + SPARE > room:
        raise ConvertError(_no_space(needed))
    try:
        with tempfile.TemporaryDirectory(prefix=".convert-", dir=path.parent) as folder:
            part = Path(folder) / "copy.mov"
            errors = _encode(_command(source, slow, f"{mark} {'slow' if slow else 'fast'}", part), source.duration, cancel, progress)
            made = float(_probe_data(part, cancel)["format"]["duration"])
            if errors and made < source.duration * 0.98 - 0.5:
                raise ConvertError(DAMAGED)
            target = _target(path, mark, cancel)[0]
            cancel.commit(lambda: part.replace(target))
    except (subprocess.CalledProcessError, KeyError) as exc:
        raise ConvertError(DAMAGED) from exc
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise ConvertError(_no_space(max(needed, 2 * room))) from exc
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise ConvertError(READ_ONLY) from exc
        raise
    return {"path": str(target), "made": True}
