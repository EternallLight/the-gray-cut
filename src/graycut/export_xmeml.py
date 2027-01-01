"""FCP7 xmeml export (D9).

Audio idiom reverse-engineered from the user's own Premiere export of his
hand-edited sequence ("Cmux - main", /Volumes/.../Cmux - main.xml, read-only):
Premiere represents a MONO talking-head clip as ONE mono audio track carrying
one clipitem per timeline position, centered by a Balance panner at 0.5. Our
earlier dual-exploded-stereo idiom did NOT survive Premiere's importer — it
collapsed to a single A1 whose clips imported as the LEFT half of a stereo pair
(1:L badge), so audio played left-only. This mono clip idiom is what Premiere
round-trips.

The sequence master format (<numOutputChannels> + <outputs>) is deliberately
OMITTED: Premiere's own FCP7 export of a STEREO-master sequence is lossy — it
writes numOutputChannels=1 + two mono output groups, which reimports as a MONO
master (one meter column). With the block ABSENT, Premiere defaults the imported
sequence to a STEREO master (two meters), matching the hand-edited sequences —
verified twice on the user's machine. Centering is independent of this; it lives
at the track/clipitem level.

Verified against the reference: audio clipitem sourcetrack <trackindex> is 1
(86/95 mono clipitems, incl. the 1.mp4 clip; the 0 seen in a small sample was a
9-clip outlier). Markers on low-confidence / ad-lib spans. Frame-snapped (D12)."""
from __future__ import annotations

import copy
import hashlib
import math
import shutil
import struct
import tempfile
import zlib
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from itertools import accumulate
from pathlib import Path

import numpy as np

from .broll_effects import EffectPlan, HighlightPlan, effect_plan, zoom_share
from .broll_inset import InsetAppearance, card_size, display_size
from .broll_timeline import HIGHLIGHT_PAD, OverlayClip, graphics_audio_allowed
from .export_safety import validate_export_paths
from .models import Asset, EditSegment, Sentence
from .timeutil import frames, snap

TIMEBASE = 30                # nominal; phase-0: safe for the timeline (VFR is mild)
HIGHLIGHT_FILL = (255, 255, 255)
HIGHLIGHT_GLOW = (234, 175, 72)


def ref_take(assets: dict[str, Asset]) -> Asset:
    """The FIRST Take anchors the canonical sequence spec, so timeline order (an
    external clip dropped first) can never redefine the sequence. A registry with
    no Take (external-only timeline) falls back to its first asset."""
    if not assets:
        raise ValueError("empty asset registry — nothing anchors the sequence spec")
    takes = [a for a in assets.values() if not a.is_external]
    return takes[0] if takes else next(iter(assets.values()))


def sequence_spec(assets: dict[str, Asset]) -> tuple[int, int]:
    """Canonical display size: the reference Take's dimensions after rotation."""
    a = ref_take(assets)
    return (a.height, a.width) if a.rotation % 180 == 90 else (a.width, a.height)


def sequence_size(assets: dict[str, Asset], media=(), stored=None) -> tuple[int, int]:
    if stored:
        return tuple(stored)
    ranked = [*(a for a in assets.values() if not a.is_external),
              *(entry.asset for entry in media if entry.role in ('screencast', 'video')), *assets.values()]
    chosen = next((a for a in ranked if a.width > 0 and a.height > 0), None)
    return display_size(chosen) if chosen else (1920, 1080)

# Center-Balance mono audio track, copied verbatim from "Cmux - main" track 1.
MONO_TRACK_ATTRS = {
    "premiereTrackType": "Mono",
    "totalExplodedTrackCount": "1",
    "currentExplodedTrackIndex": "0",
    "PannerCurrentValue": "0.5",
    "PannerIsInverted": "true",
    "PannerName": "Balance",
    "PannerStartKeyframe": "-91445760000000000,0.5,0,0,0,0,0,0",
}


STEREO_TRACK_ATTRS = {
    "premiereTrackType": "Stereo",
    "totalExplodedTrackCount": "2",
    "currentExplodedTrackIndex": "0",
}


def _rate(parent: ET.Element) -> None:
    r = ET.SubElement(parent, "rate")
    ET.SubElement(r, "timebase").text = str(TIMEBASE)
    ET.SubElement(r, "ntsc").text = "FALSE"


def _file_el(clip: ET.Element, asset: Asset, defined: set[str]) -> None:
    fid = f"file-{asset.id}"
    f = ET.SubElement(clip, "file", id=fid)
    if fid in defined:
        return                                   # later uses are bare id refs
    defined.add(fid)
    ET.SubElement(f, "name").text = asset.filename
    # file: URI, not a bare path — spaces/non-ASCII need percent-escaping
    ET.SubElement(f, "pathurl").text = Path(asset.path).resolve().as_uri()
    tc = ET.SubElement(f, "timecode")
    ET.SubElement(tc, "string").text = "00:00:00:00"
    ET.SubElement(tc, "displayformat").text = "NDF"
    _rate(tc)
    _rate(f)
    ET.SubElement(f, "duration").text = str(frames(asset.duration_s, TIMEBASE))
    media = ET.SubElement(f, "media")
    v = ET.SubElement(media, "video")
    sc = ET.SubElement(v, "samplecharacteristics")
    _rate(sc)
    ET.SubElement(sc, "width").text = str(asset.width)
    ET.SubElement(sc, "height").text = str(asset.height)
    ET.SubElement(sc, "pixelaspectratio").text = "square"
    if asset.has_audio:                          # silent media: no audio metadata at all
        a = ET.SubElement(media, "audio")
        asc = ET.SubElement(a, "samplecharacteristics")
        ET.SubElement(asc, "depth").text = "16"
        ET.SubElement(asc, "samplerate").text = str(asset.audio_sample_rate)
        ET.SubElement(a, "channelcount").text = str(asset.audio_channels or 1)


def _clip_bounds(seg: EditSegment) -> tuple[int, int]:
    return snap(seg.source_in_s, seg.source_out_s, TIMEBASE)


def clip_runs(segments: list[EditSegment], nests: Sequence[range] = ()) -> list[range]:
    edges = {r.start for r in nests} | {r.stop for r in nests}
    runs: list[range] = []
    for i, seg in enumerate(segments):
        if (runs and i not in edges and seg.asset_id == segments[i - 1].asset_id
                and _clip_bounds(segments[i - 1])[1] == _clip_bounds(seg)[0]):
            runs[-1] = range(runs[-1].start, i + 1)
        else:
            runs.append(range(i, i + 1))
    return runs


def run_bounds(segments: list[EditSegment], run: range) -> tuple[int, int]:
    return _clip_bounds(segments[run.start])[0], _clip_bounds(segments[run[-1]])[1]


def _conform(clip: ET.Element, asset: Asset, width: int, height: int) -> None:
    """Letterbox-fit a clip whose display size differs from the sequence spec
    (Basic Motion Scale, centered by default) so Premiere shows the same framing
    the rendered MP4 does — without it a mismatched external plays at native size."""
    dw, dh = (asset.height, asset.width) if asset.rotation % 180 == 90 \
        else (asset.width, asset.height)
    if (dw, dh) == (width, height):
        return
    pct = round(min(width / dw, height / dh) * 100, 2)
    flt = ET.SubElement(clip, "filter")
    eff = ET.SubElement(flt, "effect")
    ET.SubElement(eff, "name").text = "Basic Motion"
    ET.SubElement(eff, "effectid").text = "basic"
    ET.SubElement(eff, "effectcategory").text = "motion"
    ET.SubElement(eff, "effecttype").text = "motion"
    ET.SubElement(eff, "mediatype").text = "video"
    par = ET.SubElement(eff, "parameter", authoringApp="PremierePro")
    ET.SubElement(par, "parameterid").text = "scale"
    ET.SubElement(par, "name").text = "Scale"
    ET.SubElement(par, "valuemin").text = "0"
    ET.SubElement(par, "valuemax").text = "1000"
    ET.SubElement(par, "value").text = f"{pct:g}"


def _link(clip: ET.Element, i: int, audio_id: int, audio_ordinal: int) -> None:
    """Pair the video clipitem (clipitem-i) with its audio clipitem. clipindex is
    each clip's ordinal WITHIN ITS OWN track — after a silent clip the audio
    ordinal falls behind the video one, so the two indexes diverge."""
    for ref, mt, idx in ((f"clipitem-{i}", "video", i),
                         (f"clipitem-{audio_id}", "audio", audio_ordinal)):
        lk = ET.SubElement(clip, "link")
        ET.SubElement(lk, "linkclipref").text = ref
        ET.SubElement(lk, "mediatype").text = mt
        ET.SubElement(lk, "trackindex").text = "1"
        ET.SubElement(lk, "clipindex").text = str(idx)


def write_xmeml(segments: list[EditSegment], assets: dict[str, Asset],
                spans: dict[int, Sentence], path: str, *, overlays: Sequence[OverlayClip] = (),
                insets: Sequence[InsetAppearance] = (),
                inset_crops: dict[str, dict] | None = None, nests: Sequence[range] = (), media=(),
                size=None, name=None) -> None:
    if any(hasattr(segment, 'timeline_start_frame') for segment in segments):
        raise ValueError('Flexible tracks require the native Premiere export workflow.')
    validate_export_paths([path], assets)
    runs = clip_runs(segments, nests)
    heads = [segments[run.start] for run in runs]
    bounds = [run_bounds(segments, run) for run in runs]
    n = len(runs)
    total = sum(out_f - in_f for in_f, out_f in bounds)
    if overlays:
        total = max(total, max(clip.end_frame for clip in overlays))
        overlay_ids = {clip.asset_id for clip in overlays}
        base_ids = {seg.asset_id for seg in segments}
        sequence_assets = {aid: asset for aid, asset in assets.items()
                           if aid not in overlay_ids or aid in base_ids}
    else:
        sequence_assets = assets
    ref = ref_take(sequence_assets) if sequence_assets else None
    width, height = sequence_size(assets, media, size)

    # audio clipitem ids: allocated only for segments whose asset has audio, so a
    # silent external can't mint a clipitem that links to nothing
    audio_id: dict[int, int] = {}
    for i, seg in enumerate(heads, 1):
        if assets[seg.asset_id].has_audio:
            audio_id[i] = n + len(audio_id) + 1

    xmeml = ET.Element("xmeml", version="5")
    seq = ET.SubElement(xmeml, "sequence", explodedTracks="true")
    ET.SubElement(seq, "name").text = name or "thegraycut rough cut"
    ET.SubElement(seq, "duration").text = str(total)
    _rate(seq)
    media = ET.SubElement(seq, "media")

    # ---- video track ----
    video = ET.SubElement(media, "video")
    fmt = ET.SubElement(video, "format")
    sc = ET.SubElement(fmt, "samplecharacteristics")
    ET.SubElement(sc, "width").text = str(width)
    ET.SubElement(sc, "height").text = str(height)
    ET.SubElement(sc, "pixelaspectratio").text = "square"
    _rate(sc)
    vtrack = ET.SubElement(video, "track")

    defined: set[str] = set()
    tstart = 0
    for i, (seg, (in_f, out_f)) in enumerate(zip(heads, bounds), 1):
        asset = assets[seg.asset_id]
        dur = out_f - in_f
        clip = ET.SubElement(vtrack, "clipitem", id=f"clipitem-{i}")
        ET.SubElement(clip, "name").text = asset.filename
        ET.SubElement(clip, "enabled").text = "TRUE"
        ET.SubElement(clip, "start").text = str(tstart)
        ET.SubElement(clip, "end").text = str(tstart + dur)
        ET.SubElement(clip, "in").text = str(in_f)
        ET.SubElement(clip, "out").text = str(out_f)
        _file_el(clip, asset, defined)
        ET.SubElement(clip, "compositemode").text = "normal"
        _conform(clip, asset, width, height)
        if i in audio_id:
            _link(clip, i, audio_id[i], audio_id[i] - n)
        tstart += dur

    # ---- audio: ONE center-balanced mono track (plays centered, round-trips).
    # No master-format block (<numOutputChannels>/<outputs>) -> Premiere defaults to a
    # STEREO master; emitting Premiere's own lossy block reimports as mono (module docstring).
    audio = ET.SubElement(media, "audio")
    afmt = ET.SubElement(audio, "format")
    asc = ET.SubElement(afmt, "samplecharacteristics")
    ET.SubElement(asc, "depth").text = "16"
    ET.SubElement(asc, "samplerate").text = str(ref.audio_sample_rate if ref else 48000)
    atrack = ET.SubElement(audio, "track", MONO_TRACK_ATTRS)
    ET.SubElement(atrack, "enabled").text = "TRUE"
    ET.SubElement(atrack, "locked").text = "FALSE"
    ET.SubElement(atrack, "outputchannelindex").text = "1"
    tstart = 0
    for i, (seg, (in_f, out_f)) in enumerate(zip(heads, bounds), 1):
        dur = out_f - in_f
        if i not in audio_id:                    # silent clip: timeline gap, no clipitem
            tstart += dur
            continue
        clip = ET.SubElement(atrack, "clipitem", id=f"clipitem-{audio_id[i]}",
                             premiereChannelType="mono")
        ET.SubElement(clip, "name").text = assets[seg.asset_id].filename
        ET.SubElement(clip, "enabled").text = "TRUE"
        ET.SubElement(clip, "start").text = str(tstart)
        ET.SubElement(clip, "end").text = str(tstart + dur)
        ET.SubElement(clip, "in").text = str(in_f)
        ET.SubElement(clip, "out").text = str(out_f)
        ET.SubElement(clip, "file", id=f"file-{seg.asset_id}")
        st = ET.SubElement(clip, "sourcetrack")
        ET.SubElement(st, "mediatype").text = "audio"
        ET.SubElement(st, "trackindex").text = "1"   # verified: channel 1 (mono idiom)
        _link(clip, i, audio_id[i], audio_id[i] - n)
        tstart += dur

    shown: list[HighlightPlan] = []
    screencasts = [clip for clip in overlays if clip.kind == 'screencast']
    graphics = sorted((clip for clip in overlays if clip.kind == 'motion_graphics'), key=lambda clip: clip.start_frame)
    if overlays:
        overlay_track = ET.SubElement(video, "track")
        first_id = n + len(audio_id) + 1
        for i, overlay in enumerate(sorted(screencasts, key=lambda clip: clip.start_frame), first_id):
            asset = assets[overlay.asset_id]
            clip_in, clip_out, length = _overlay_frames(overlay, asset)
            clip = ET.SubElement(overlay_track, "clipitem", id=f"clipitem-{i}")
            ET.SubElement(clip, "name").text = asset.filename
            ET.SubElement(clip, "enabled").text = "TRUE" if overlay.visible else "FALSE"
            ET.SubElement(clip, "start").text = str(overlay.start_frame)
            ET.SubElement(clip, "end").text = str(overlay.end_frame)
            ET.SubElement(clip, "duration").text = str(length)
            ET.SubElement(clip, "in").text = str(clip_in)
            ET.SubElement(clip, "out").text = str(clip_out)
            _file_el(clip, asset, defined)
            ET.SubElement(clip, "compositemode").text = "normal"
            plan = effect_plan(overlay, asset, (width, height), TIMEBASE)
            shown += [highlight for highlight in plan.highlights if highlight.status == 'shown']
            scale_keys, center_keys = _zoom_keys(plan, clip_in - overlay.start_frame, overlay.speed,
                                                 display_size(asset), (width, height))
            if scale_keys:
                _basic_motion(clip, plan.conform.scale * 100, 0, 0, scale_keys, center_keys)
            else:
                _conform(clip, asset, width, height)
            _retime(clip, overlay.speed, clip_in, clip_out, length)
            if overlay.opacity < 1:
                _opacity(clip, overlay.opacity * 100)
    if shown:
        _highlights(video, shown, Path(path), width, height)

    run_of = {i: r for r, run in enumerate(runs, 1) for i in run}
    for number, nest in enumerate(nests, 1):
        members = range(run_of[nest.start], run_of[nest[-1]] + 1)
        _nest(seq, vtrack, atrack, number, [f"clipitem-{r}" for r in members],
              [f"clipitem-{audio_id[r]}" for r in members if r in audio_id])
    if nests:
        _reindex_links(seq)
    _markers(seq, segments, spans)
    if inset_crops:
        components = [dict(asset_id=s.asset_id, policy=s.kind, start_frame=start,
                           duration_frames=hi-lo, source_in_s=lo/TIMEBASE, speed=1.0, track_id='v1')
                      for s, (lo, hi), start in zip(heads, bounds, accumulate([0] + [hi-lo for lo, hi in bounds]))]
        _write_inset_project(xmeml, components, assets, path, insets, inset_crops, width, height)
    if graphics:
        _motion_graphics(video, audio, graphics, assets, width, height, defined)
    ET.indent(xmeml, space="  ")
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".graycut-xmeml-") as directory:
        staged = Path(directory) / destination.name
        ET.ElementTree(xmeml).write(staged, encoding="utf-8", xml_declaration=True)
        if destination.exists():
            shutil.copymode(destination, staged)
        staged.replace(destination)


def _overlay_frames(overlay: OverlayClip, asset: Asset) -> tuple[int, int, int]:
    clip_in = round(overlay.source_in_s * TIMEBASE / overlay.speed)
    clip_out = clip_in + overlay.duration_frames
    return clip_in, clip_out, max(clip_out, int(asset.duration_s * TIMEBASE / overlay.speed))


def _motion_graphics(video: ET.Element, audio: ET.Element, graphics: list[OverlayClip], assets: dict[str, Asset],
                     width: int, height: int, defined: set[str]) -> None:
    vtrack = ET.SubElement(video, "track")
    atrack = ET.SubElement(audio, "track", STEREO_TRACK_ATTRS)
    ET.SubElement(atrack, "enabled").text = "TRUE"
    ET.SubElement(atrack, "locked").text = "FALSE"
    video_index, audio_index = len(video.findall("track")), len(audio.findall("track"))
    sounds = 0
    for k, overlay in enumerate(graphics, 1):
        asset = assets[overlay.asset_id]
        clip_in, clip_out, length = _overlay_frames(overlay, asset)
        timing = (("name", asset.filename), ("enabled", "TRUE" if overlay.visible else "FALSE"),
                  ("start", overlay.start_frame), ("end", overlay.end_frame), ("duration", length),
                  ("in", clip_in), ("out", clip_out))
        clip = ET.SubElement(vtrack, "clipitem", id=f"mg-{k}")
        for tag, value in timing:
            ET.SubElement(clip, tag).text = str(value)
        _file_el(clip, asset, defined)
        ET.SubElement(clip, "compositemode").text = "normal"
        _conform(clip, asset, width, height)
        _retime(clip, overlay.speed, clip_in, clip_out, length)
        if overlay.opacity < 1:
            _opacity(clip, overlay.opacity * 100)
        if not asset.has_audio or not graphics_audio_allowed(
                overlay.source_in_s, overlay.source_out_s, overlay.duration_frames, TIMEBASE):
            continue
        sounds += 1
        sound = ET.SubElement(atrack, "clipitem", id=f"mg-audio-{k}", premiereChannelType="stereo")
        for tag, value in timing:
            ET.SubElement(sound, tag).text = str(value)
        if not math.isclose(overlay.speed, 1, abs_tol=1e-9):
            _retime(sound, overlay.speed, clip_in, clip_out, length)
            sound.findall('filter')[-1].find('effect/mediatype').text = 'audio'
        ET.SubElement(sound, "file", id=f"file-{asset.id}")
        source = ET.SubElement(sound, "sourcetrack")
        ET.SubElement(source, "mediatype").text = "audio"
        ET.SubElement(source, "trackindex").text = "1"
        for owner in (clip, sound):
            for ref, mediatype, trackindex, clipindex in ((f"mg-{k}", "video", video_index, k),
                                                          (f"mg-audio-{k}", "audio", audio_index, sounds)):
                link = ET.SubElement(owner, "link")
                ET.SubElement(link, "linkclipref").text = ref
                ET.SubElement(link, "mediatype").text = mediatype
                ET.SubElement(link, "trackindex").text = str(trackindex)
                ET.SubElement(link, "clipindex").text = str(clipindex)


def _nest(seq: ET.Element, vtrack: ET.Element, atrack: ET.Element | None, number: int,
          video_ids: list[str], audio_ids: list[str]) -> None:
    clips = {clip.get("id"): clip for track in (vtrack, atrack) if track is not None for clip in track.findall("clipitem")}
    video = [clips[identity] for identity in video_ids]
    audio = [clips[identity] for identity in audio_ids]
    members = set(video_ids + audio_ids)
    external = {"video": {}, "audio": {}}
    for kind, moved in (("video", video), ("audio", audio)):
        for clip in moved:
            for link in clip.findall("link"):
                ref = link.findtext("linkclipref")
                if ref not in members:
                    external[kind][ref] = copy.deepcopy(link)
                    clip.remove(link)
    start, end = int(video[0].findtext("start")), int(video[-1].findtext("end"))
    nest = copy.deepcopy(seq)
    nest.set("id", f"sequence-nest-{number}")
    nest.find("name").text = str(number)
    nest.find("duration").text = str(end - start)
    for marker in nest.findall("marker"):
        nest.remove(marker)
    for kind, moved, original in (("video", video, vtrack), ("audio", audio, atrack)):
        if original is None:
            continue
        media = nest.find(f"./media/{kind}")
        tracks = media.findall("track")
        selected = tracks[seq.findall(f"./media/{kind}/track").index(original)]
        for extra in tracks:
            if extra is not selected:
                media.remove(extra)
        for clip in selected.findall("clipitem"):
            selected.remove(clip)
        for clip in moved:
            for tag in ("start", "end"):
                clip.find(tag).text = str(int(clip.findtext(tag)) - start)
            selected.append(clip)
    for kind, track, moved in (("video", vtrack, video), ("audio", atrack, audio)):
        if not moved:
            continue
        index = list(track).index(moved[0])
        for clip in moved:
            track.remove(clip)
        attrs = {}
        if kind == "audio":
            attrs["premiereChannelType"] = "mono" if track.get("premiereTrackType") == "Mono" else "stereo"
        clip = ET.Element("clipitem", id=f"nest-{kind}-{number}", **attrs)
        track.insert(index, clip)
        ET.SubElement(clip, "name").text = str(number)
        ET.SubElement(clip, "enabled").text = "TRUE"
        for tag, value in (("start", start), ("end", end), ("in", 0), ("out", end - start)):
            ET.SubElement(clip, tag).text = str(value)
        if kind == "video":
            clip.append(nest)
            ET.SubElement(clip, "compositemode").text = "normal"
        else:
            ET.SubElement(clip, "sequence", id=nest.get("id"))
            source = ET.SubElement(clip, "sourcetrack")
            ET.SubElement(source, "mediatype").text = "audio"
            ET.SubElement(source, "trackindex").text = "1"
        if audio:
            for ref, mediatype in ((f"nest-video-{number}", "video"), (f"nest-audio-{number}", "audio")):
                link = ET.SubElement(clip, "link")
                ET.SubElement(link, "linkclipref").text = ref
                ET.SubElement(link, "mediatype").text = mediatype
                ET.SubElement(link, "trackindex").text = "1"
                ET.SubElement(link, "clipindex").text = "0"
        clip.extend(external[kind].values())
    replacements = {identity: f"nest-video-{number}" for identity in video_ids}
    replacements.update({identity: f"nest-audio-{number}" for identity in audio_ids})
    for clip in seq.findall("./media/video/track/clipitem") + seq.findall("./media/audio/track/clipitem"):
        seen = set()
        for link in clip.findall("link"):
            ref = link.find("linkclipref")
            ref.text = replacements.get(ref.text, ref.text)
            if ref.text in seen:
                clip.remove(link)
            seen.add(ref.text)
    _reindex_links(nest)


def _reindex_links(seq: ET.Element) -> None:
    where = {}
    for kind in ("video", "audio"):
        for t, track in enumerate(seq.findall(f"./media/{kind}/track"), 1):
            for c, clip in enumerate(track.findall("clipitem"), 1):
                where[clip.get("id")] = (t, c)
    for kind in ("video", "audio"):
        for track in seq.findall(f"./media/{kind}/track"):
            for link in track.findall("clipitem/link"):
                t, c = where[link.findtext("linkclipref")]
                link.find("trackindex").text = str(t)
                link.find("clipindex").text = str(c)


def _markers(seq: ET.Element, segments, spans) -> None:
    starts = accumulate((out_f - in_f for in_f, out_f in map(_clip_bounds, segments)), initial=0)
    for seg, tstart in zip(segments, starts):
        if not seg.markers:
            continue
        span = spans.get(seg.span_id)
        m = ET.SubElement(seq, "marker")
        ET.SubElement(m, "name").text = ", ".join(seg.markers)
        ET.SubElement(m, "comment").text = (
            f"[{'/'.join(seg.markers)}] {(span.text[:80] if span else '')}").strip()
        ET.SubElement(m, "in").text = str(tstart)
        ET.SubElement(m, "out").text = "-1"


def _retime(clip: ET.Element, speed: float, clip_in: int, clip_out: int, length: int) -> None:
    flt = ET.SubElement(clip, "filter")
    effect = ET.SubElement(flt, "effect")
    for name, value in (("name", "Time Remap"), ("effectid", "timeremap"),
                        ("effectcategory", "motion"), ("effecttype", "motion"),
                        ("mediatype", "video")):
        ET.SubElement(effect, name).text = value
    for pid, name, value in (("variablespeed", "Variable Speed", "0"),
                             ("speed", "speed", f"{speed * 100:.15g}"),
                             ("reverse", "Reverse", "FALSE"),
                             ("frameblending", "Frame Blending", "FALSE")):
        parameter = ET.SubElement(effect, "parameter")
        ET.SubElement(parameter, "parameterid").text = pid
        ET.SubElement(parameter, "name").text = name
        ET.SubElement(parameter, "value").text = value
    graph = ET.SubElement(effect, "parameter")
    ET.SubElement(graph, "parameterid").text = "graphdict"
    ET.SubElement(graph, "name").text = "graphdict"
    keys = [(clip_in, "speedkfin"), (clip_out, "speedkfout")]
    if clip_in:
        keys.insert(0, (0, "speedkfstart"))
    if length > clip_out:
        keys.append((length, "speedkfend"))
    for when, flag in keys:
        key = ET.SubElement(graph, "keyframe")
        ET.SubElement(key, "when").text = str(when)
        ET.SubElement(key, "value").text = f"{when * speed:.15g}"
        ET.SubElement(key, "speedvirtualkf").text = "TRUE"
        ET.SubElement(key, flag).text = "TRUE"


def _new_sequence(xmeml: ET.Element, seq_id: str, name: str, total: int,
                  width: int, height: int):
    seq = ET.SubElement(xmeml, "sequence", id=seq_id)
    ET.SubElement(seq, "name").text = name
    ET.SubElement(seq, "duration").text = str(total)
    _rate(seq)
    media = ET.SubElement(seq, "media")
    video = ET.SubElement(media, "video")
    fmt = ET.SubElement(video, "format")
    sc = ET.SubElement(fmt, "samplecharacteristics")
    ET.SubElement(sc, "width").text = str(width)
    ET.SubElement(sc, "height").text = str(height)
    ET.SubElement(sc, "pixelaspectratio").text = "square"
    _rate(sc)
    return seq, video, media


def _zoom_keys(plan: EffectPlan, shift: int, speed: float, display: tuple[int, int], sequence: tuple[int, int]):
    scale, owner = {}, {}
    for zoom in plan.zooms:
        if zoom.status != 'applied':
            continue
        steps = [(zoom.start_s, plan.conform), (zoom.in_end_s, zoom.hold), (zoom.out_start_s, zoom.hold)]
        if zoom.out_start_s < zoom.end_s:
            steps.append((zoom.end_s, plan.conform))
        keys = {round(seconds * TIMEBASE) + shift: transform.scale for seconds, transform in steps}
        room = zoom.hold.scale - plan.conform.scale
        for start, end in ((zoom.start_s, zoom.in_end_s), (zoom.out_start_s, zoom.end_s)):
            keys.update((frame + shift, plan.conform.scale + room * zoom_share(zoom, frame / TIMEBASE))
                        for frame in range(round(start * TIMEBASE) + 1, round(end * TIMEBASE)))
        scale.update(keys)
        owner.update((edge(round(when * speed, 6)), zoom) for when in keys for edge in (math.floor, math.ceil))
    times = [round(when * speed, 6) for when in sorted(scale)]
    sizes = [scale[when] for when in sorted(scale)]
    size = {frame: _interpolate(frame, times, sizes) for frame in owner}
    # Premiere reads center keys in whole media frames, so they must not outrun a scale dip between two.
    for low in sorted({math.floor(time) for time in times if time % 1}):
        inside = [(size[low] + (size[low + 1] - size[low]) * (time - low), value)
                  for time, value in zip(times, sizes) if low < time < low + 1]
        floor = min(size[low], size[low + 1], *(value for _, value in inside))
        keep = 0 if owner[low] is not owner[low + 1] else min(
            ((value - floor) / (line - floor) for line, value in inside if value < line), default=1)
        if keep < 1:
            size[low], size[low + 1] = (floor + keep * (side - floor) for side in (size[low], size[low + 1]))
    center = []
    for frame, zoom in sorted(owner.items()):
        room = zoom.hold.scale - plan.conform.scale
        share = min(1, (size[frame] - plan.conform.scale) / room) if room > 0 else 1
        center.append((frame, *((start + share * (end - start) - full / 2) / shown for start, end, full, shown in zip(
            (plan.conform.center_x, plan.conform.center_y), (zoom.hold.center_x, zoom.hold.center_y), sequence, display))))
    return [(when, value * 100) for when, value in sorted(scale.items())], center


def _interpolate(at: float, times: list[float], values: list[float]) -> float:
    if at <= times[0]:
        return values[0]
    for t0, t1, v0, v1 in zip(times, times[1:], values, values[1:]):
        if at <= t1:
            return v0 + (v1 - v0) * (at - t0) / (t1 - t0)
    return values[-1]


def _highlights(video: ET.Element, highlights: list[HighlightPlan], path: Path,
                width: int, height: int) -> None:
    folder = path.with_name(f"{path.stem} highlights")
    folder.mkdir(parents=True, exist_ok=True)
    tracks = {"fill": ET.SubElement(video, "track"), "glow": ET.SubElement(video, "track")}
    defined: set[str] = set()
    for i, highlight in enumerate(sorted(highlights, key=lambda h: h.start_s), 1):
        start, end = round(highlight.start_s * TIMEBASE), round(highlight.end_s * TIMEBASE)
        fade_in, fade_out = round(highlight.fade_in_s * TIMEBASE), round(highlight.fade_out_s * TIMEBASE)
        length = end - start
        opacity = {0: 0 if fade_in else 100, fade_in: 100, length - fade_out: 100, length: 0 if fade_out else 100}
        for kind, mode in (("fill", "multiply"), ("glow", "normal")):
            png = _highlight_png(kind, highlight.frame_rect, width, height, highlight.pad)
            still = folder / f"highlight-{kind}-{hashlib.sha256(png).hexdigest()[:12]}.png"
            if not still.exists():
                staged = folder / f".{still.name}"
                staged.write_bytes(png)
                staged.replace(still)
            clip = ET.SubElement(tracks[kind], "clipitem", id=f"highlight-{kind}-{i}")
            ET.SubElement(clip, "name").text = still.name
            ET.SubElement(clip, "enabled").text = "TRUE"
            for tag, value in (("start", start), ("end", end), ("in", 0), ("out", length)):
                ET.SubElement(clip, tag).text = str(value)
            ET.SubElement(clip, "alphatype").text = "straight"
            _still_file(clip, still, width, height, defined)
            ET.SubElement(clip, "compositemode").text = mode
            _opacity(clip, 100, list(opacity.items()))


def _still_file(clip: ET.Element, still: Path, width: int, height: int, defined: set[str]) -> None:
    file = ET.SubElement(clip, "file", id=f"file-{still.stem}")
    if file.get("id") in defined:
        return
    defined.add(file.get("id"))
    ET.SubElement(file, "name").text = still.name
    ET.SubElement(file, "pathurl").text = still.resolve().as_uri()
    _rate(file)
    ET.SubElement(file, "duration").text = str(3600 * TIMEBASE)
    sc = ET.SubElement(ET.SubElement(ET.SubElement(file, "media"), "video"), "samplecharacteristics")
    _rate(sc)
    ET.SubElement(sc, "width").text = str(width)
    ET.SubElement(sc, "height").text = str(height)
    ET.SubElement(sc, "pixelaspectratio").text = "square"


def _highlight_png(kind: str, rect, width: int, height: int, pad=HIGHLIGHT_PAD) -> bytes:
    unit = height / 2160
    pad_x, pad_y = pad[0] * unit, pad[1] * unit
    x, y, w, h = rect[0] - pad_x, rect[1] - pad_y, rect[2] + 2 * pad_x, rect[3] + 2 * pad_y
    reach, feather, radius = 32 * unit, 4 * unit, min(44 * unit, w / 2, h / 2)
    left, top = min(width, max(0, math.floor(x - reach))), min(height, max(0, math.floor(y - reach)))
    right, bottom = max(left, min(width, math.ceil(x + w + reach))), max(top, min(height, math.ceil(y + h + reach)))
    rows, cols = np.mgrid[top:bottom, left:right] + .5
    qx, qy = np.abs(cols - x - w / 2) - w / 2 + radius, np.abs(rows - y - h / 2) - h / 2 + radius
    edge = np.hypot(np.maximum(qx, 0), np.maximum(qy, 0)) + np.minimum(np.maximum(qx, qy), 0) - radius
    inside = np.clip(.5 - edge / feather, 0, 1)
    alpha = inside if kind == "fill" else .55 * (1 - inside) * np.clip(1 - edge / reach, 0, 1) ** 2
    if kind == "glow":
        alpha = np.maximum(alpha, np.clip(2.5 * unit + .5 - np.abs(edge), 0, 1))
    image = np.zeros((height, width, 4), np.uint8)
    image[top:bottom, left:right, :3] = HIGHLIGHT_FILL if kind == "fill" else HIGHLIGHT_GLOW
    image[top:bottom, left:right, 3] = np.round(alpha * 255)
    if kind == "fill" and np.any(inside):
        image[:, :, :3] = 128
        image[:, :, 3] = 255
        image[top:bottom, left:right, :3] = np.round(128 + inside[:, :, None] * 127)
    raw = np.concatenate([np.zeros((height, 1), np.uint8), image.reshape(height, -1)], axis=1)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw.tobytes())) + chunk(b"IEND", b""))


def _keyframes(parameter: ET.Element, keys) -> None:
    for when, *values in keys:
        key = ET.SubElement(parameter, "keyframe")
        ET.SubElement(key, "when").text = str(when)
        value = ET.SubElement(key, "value")
        if len(values) == 1:
            value.text = f"{values[0]:.15g}"
        else:
            ET.SubElement(value, "horiz").text = f"{values[0]:.15g}"
            ET.SubElement(value, "vert").text = f"{values[1]:.15g}"


def _basic_motion(clip: ET.Element, scale: float, horiz: float, vert: float, scale_keys=(), center_keys=()) -> None:
    peak_scale = max(scale, max((value for _, value in scale_keys), default=scale))
    peak_scale = float(f"{peak_scale:.15g}")
    if peak_scale > 10000:
        raise ValueError("Clip scale exceeds Premiere Pro’s 10,000% limit")
    flt = ET.SubElement(clip, "filter")
    eff = ET.SubElement(flt, "effect")
    ET.SubElement(eff, "name").text = "Basic Motion"
    ET.SubElement(eff, "effectid").text = "basic"
    ET.SubElement(eff, "effectcategory").text = "motion"
    ET.SubElement(eff, "effecttype").text = "motion"
    ET.SubElement(eff, "mediatype").text = "video"
    par = ET.SubElement(eff, "parameter", authoringApp="PremierePro")
    ET.SubElement(par, "parameterid").text = "scale"
    ET.SubElement(par, "name").text = "Scale"
    ET.SubElement(par, "valuemin").text = "0"
    ET.SubElement(par, "valuemax").text = "10000" if peak_scale > 1000 else "1000"
    ET.SubElement(par, "value").text = f"{scale:.15g}"
    _keyframes(par, scale_keys)
    center = ET.SubElement(eff, "parameter", authoringApp="PremierePro")
    ET.SubElement(center, "parameterid").text = "center"
    ET.SubElement(center, "name").text = "Center"
    value = ET.SubElement(center, "value")
    ET.SubElement(value, "horiz").text = f"{horiz:.15g}"
    ET.SubElement(value, "vert").text = f"{vert:.15g}"
    _keyframes(center, center_keys)


def _opacity(clip: ET.Element, percent: float, keys=()) -> None:
    eff = ET.SubElement(ET.SubElement(clip, "filter"), "effect")
    ET.SubElement(eff, "name").text = "Opacity"
    ET.SubElement(eff, "effectid").text = "opacity"
    ET.SubElement(eff, "effectcategory").text = "motion"
    ET.SubElement(eff, "effecttype").text = "motion"
    ET.SubElement(eff, "mediatype").text = "video"
    par = ET.SubElement(eff, "parameter", authoringApp="PremierePro")
    ET.SubElement(par, "parameterid").text = "opacity"
    ET.SubElement(par, "name").text = "opacity"
    ET.SubElement(par, "valuemin").text = "0"
    ET.SubElement(par, "valuemax").text = "100"
    ET.SubElement(par, "value").text = f"{percent:.15g}"
    _keyframes(par, keys)


def _keyed_opacity(clip, component, lo):
    from .tracks import keyed

    keys = component['keyframes']['opacity']
    speed, length = component['speed'], component['duration_frames']
    first, last = (component.get(k, 0) for k in ('video_fade_in_frames', 'video_fade_out_frames'))

    def opacity_at(frame):
        return keyed(keys, component['source_in_s']+frame*speed/TIMEBASE)[0]

    def value_at(frame):
        return opacity_at(frame)*min(1, frame/first if first else 1, (length-frame)/last if last else 1)*100

    points = sorted({0, length, *(f for point in keys if 0 < (f := (point[0]-component['source_in_s'])*TIMEBASE/speed) < length),
                     *(f for f in (first, length-last) if 0 < f < length)})
    frames = {edge(round(f, 6)) for f in points for edge in (math.floor, math.ceil)}
    for a, b in zip(points, points[1:]):
        if ((a+b)/2 < first or (a+b)/2 > length-last) and opacity_at(a) != opacity_at(b):
            frames.update(range(math.floor(a)+1, math.ceil(b)))
    _opacity(clip, value_at(0), [(lo+f, value_at(f)) for f in sorted(frames)])


def inset_target(width: int, height: int) -> tuple[float, float, int, int]:
    card_w, card_h = card_size(width, height)
    return width - width * 0.05 - card_w / 2, height - height * 0.05 - card_h / 2, card_w, card_h


def _named_track(parent: ET.Element, name: str) -> ET.Element:
    track = ET.SubElement(parent, "track")
    ET.SubElement(track, "name").text = name
    return track


def _write_inset_project(xmeml: ET.Element, components: list[dict],
                         assets: dict[str, Asset], path: str, insets: Sequence[InsetAppearance], inset_crops: dict[str, dict],
                         width: int, height: int) -> None:
    main = xmeml.find('sequence')
    total = int(main.findtext('duration'))
    main.set('id', 'sequence-main')
    main.find('name').text = 'Talking Head Main'
    xmeml.remove(main)
    xmeml.set('version', '4')
    target_x, target_y, card_w, card_h = inset_target(width, height)
    project = ET.SubElement(xmeml, "project")
    ET.SubElement(project, "name").text = Path(path).stem
    children = ET.SubElement(project, "children")

    edit, edit_video, _ = _new_sequence(children, "sequence-edit", "Talking Head Edit",
                                        total, card_w, card_h)
    edit_track = _named_track(edit_video, "Talking head")
    defined: set[str] = set()
    edit_tracks = {}
    for i, component in enumerate(components, 1):
        asset = assets[component['asset_id']]
        duration = component['duration_frames']
        tstart = component['start_frame']
        speed = component['speed']
        in_f = round(component['source_in_s'] * TIMEBASE / speed)
        out_f = in_f + duration
        crop = inset_crops.get(component['asset_id'])
        if crop is not None and component['policy'] in {'speech', 'source'}:
            track_id = component['track_id']
            if track_id not in edit_tracks:
                edit_tracks[track_id] = edit_track if not edit_tracks else _named_track(edit_video, f'Talking head {len(edit_tracks) + 1}')
            clip = ET.SubElement(edit_tracks[track_id], "clipitem", id=f"edit-{i}")
            ET.SubElement(clip, "name").text = asset.filename
            ET.SubElement(clip, "enabled").text = "TRUE"
            for tag, value in (("start", tstart), ("end", tstart + duration),
                               ("in", in_f), ("out", out_f)):
                ET.SubElement(clip, tag).text = str(value)
            _file_el(clip, asset, defined)
            ET.SubElement(clip, "compositemode").text = "normal"
            display_w, display_h = display_size(asset)
            scale = max(card_w / (crop['width'] * display_w), card_h / (crop['height'] * display_h))
            _basic_motion(clip, scale * 100,
                          (0.5 - crop['x'] - crop['width'] / 2) * scale,
                          (0.5 - crop['y'] - crop['height'] / 2) * scale)
            from .tracks import opacity_keys
            if component.get('keyframes', {}).get('opacity'):
                _keyed_opacity(clip, component, in_f)
            else:
                keys = opacity_keys(component)
                if component.get('opacity', 1) < 1 or keys:
                    _opacity(clip, component.get('opacity', 1)*100, keys)
            if not math.isclose(speed, 1, abs_tol=1e-9):
                _retime(clip, speed, in_f, out_f, max(out_f, round(asset.duration_s * TIMEBASE / speed)))

    for file in main.findall('.//file'):
        if file.get('id') in defined:
            for child in list(file):
                file.remove(child)

    inset, inset_video, _ = _new_sequence(children, "sequence-inset", "Talking Head Inset",
                                          total, card_w, card_h)
    _named_track(inset_video, "Inset background")
    speaker_track = _named_track(inset_video, "Talking head")
    speaker = ET.SubElement(speaker_track, "clipitem", id="common-speaker")
    ET.SubElement(speaker, "name").text = "Talking Head Edit"
    ET.SubElement(speaker, "enabled").text = "TRUE"
    for tag, value in (("start", 0), ("end", total), ("in", 0), ("out", total)):
        ET.SubElement(speaker, tag).text = str(value)
    ET.SubElement(speaker, "sequence", id="sequence-edit")
    ET.SubElement(speaker, "compositemode").text = "normal"

    main_video = main.find('./media/video')
    if len(main_video.findall('track')) == 1:
        _named_track(main_video, 'Spare')
    spare_track = _named_track(main_video, "Talking head inset (spare)")
    inset_track = _named_track(main_video, "Talking head inset")
    placements = [(spare_track, "inset-spare", 0, total, "FALSE")]
    placements += [(inset_track, f"inset-{i}", appearance.start_frame, appearance.end_frame, "TRUE")
                   for i, appearance in enumerate(insets, 1)]
    for track, clip_id, start, end, enabled in placements:
        clip = ET.SubElement(track, "clipitem", id=clip_id)
        ET.SubElement(clip, "name").text = "Talking Head Inset"
        ET.SubElement(clip, "enabled").text = enabled
        for tag, value in (("start", start), ("end", end), ("in", start), ("out", end)):
            ET.SubElement(clip, tag).text = str(value)
        ET.SubElement(clip, "sequence", id="sequence-inset")
        ET.SubElement(clip, "compositemode").text = "normal"
        _basic_motion(clip, 100, (target_x - width / 2) / card_w,
                      (target_y - height / 2) / card_h)

    children.append(main)
