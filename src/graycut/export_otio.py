"""OTIO secondary export (D9/D10). One video track, script-ordered clips,
markers for flagged spans. Frame-snapped at the sequence timebase (D12).

Contract: VIDEO-ONLY — there is no audio track, for External Clips included
(their audio ships in the xmeml and the rendered MP4, not here)."""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import opentimelineio as otio

from .broll_timeline import OverlayClip
from .export_safety import validate_export_paths
from .export_xmeml import TIMEBASE, clip_runs, run_bounds
from .models import Asset, EditSegment
from .timeutil import snap


def write_otio(segments: list[EditSegment], assets: dict[str, Asset], path: str, *, overlays: Sequence[OverlayClip] = ()) -> None:
    if any(hasattr(segment, 'timeline_start_frame') for segment in segments):
        raise ValueError('OTIO does not support this track arrangement or audio mix. Use Premiere XML.')
    validate_export_paths([path], assets)
    tl = otio.schema.Timeline(name="thegraycut rough cut")
    track = otio.schema.Track(name="V1", kind=otio.schema.TrackKind.Video)
    tl.tracks.append(track)
    for run in clip_runs(segments):
        asset = assets[segments[run.start].asset_id]
        in_f, out_f = run_bounds(segments, run)
        dur = out_f - in_f
        clip = otio.schema.Clip(
            name=asset.filename,
            media_reference=otio.schema.ExternalReference(
                target_url=Path(asset.path).resolve().as_uri()),
            source_range=otio.opentime.TimeRange(
                start_time=otio.opentime.RationalTime(in_f, TIMEBASE),
                duration=otio.opentime.RationalTime(dur, TIMEBASE)))
        for seg in segments[run.start:run.stop]:
            seg_in, seg_out = snap(seg.source_in_s, seg.source_out_s, TIMEBASE)
            for mk in seg.markers:
                clip.markers.append(otio.schema.Marker(
                    name=mk, marked_range=otio.opentime.TimeRange(
                        otio.opentime.RationalTime(seg_in, TIMEBASE),
                        otio.opentime.RationalTime(seg_out - seg_in, TIMEBASE))))
        track.append(clip)
    for kind, name in (("screencast", "V2"), ("motion_graphics", "V3")):
        layer = [clip for clip in overlays if clip.kind == kind]
        if not layer:
            continue
        overlay_track = otio.schema.Track(name=name, kind=otio.schema.TrackKind.Video)
        tl.tracks.append(overlay_track)
        end = 0
        for overlay in sorted(layer, key=lambda clip: clip.start_frame):
            if overlay.start_frame > end:
                overlay_track.append(otio.schema.Gap(duration=otio.opentime.RationalTime(
                    overlay.start_frame - end, TIMEBASE)))
            asset = assets[overlay.asset_id]
            clip = otio.schema.Clip(
                name=asset.filename,
                media_reference=otio.schema.ExternalReference(
                    target_url=Path(asset.path).resolve().as_uri()),
                source_range=otio.opentime.TimeRange(
                    start_time=otio.opentime.RationalTime(overlay.source_in_s * TIMEBASE, TIMEBASE),
                    duration=otio.opentime.RationalTime(overlay.duration_frames, TIMEBASE)),
                metadata={"graycut": {"clip_id": overlay.clip_id, "kind": overlay.kind,
                                     "source_in_s": overlay.source_in_s,
                                     "source_out_s": overlay.source_out_s,
                                     "owner_section_id": overlay.owner_section_id,
                                     "run_id": overlay.run_id}})
            clip.enabled = overlay.visible
            clip.effects.append(otio.schema.LinearTimeWarp(time_scalar=overlay.speed))
            overlay_track.append(clip)
            end = overlay.end_frame
    otio.adapters.write_to_file(tl, path)
