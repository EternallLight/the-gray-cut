"""External Clips in the exporters: canonical sequence format, file: pathurl,
independent audio clipitem ids (no dangling references around silent media),
OTIO video-only contract. Pure synthetic fixtures — no media; runs on a bare
checkout:

    uv run python tests/test_export_external.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.export_xmeml import sequence_spec, write_xmeml
from graycut.models import Asset, EditSegment

TMP = Path(tempfile.mkdtemp())


def _take(aid="1", rotation=0):
    return Asset(id=aid, path=f"/media/{aid}.mp4", filename=f"{aid}.mp4", duration_s=90.0,
                 r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30,
                 width=1920, height=1080, audio_sample_rate=48000, audio_channels=1,
                 sha256="x", rotation=rotation)


def _ext(path="/media/logo.mp4", has_audio=True, channels=2):
    p = Path(path)
    return Asset(id=f"ext-{p.stem}-deadbeef", path=str(p), filename=p.name, duration_s=3.0,
                 r_frame_rate="25/1", avg_frame_rate="25/1", timebase=25,
                 width=1280, height=720, audio_sample_rate=44100,
                 audio_channels=channels if has_audio else 0, sha256="y",
                 has_audio=has_audio, is_external=True)


def _seg(asset: Asset, in_s=0.0, out_s=3.0, span_id=0):
    ext = asset.id.startswith("ext-")
    return EditSegment(asset_id=asset.id, span_id=None if ext else span_id,
                       source_in_s=in_s, source_out_s=out_s, handle_before_ms=0,
                       handle_after_ms=0, confidence=1.0,
                       kind="external" if ext else "speech", seg_id=asset.id)


def _export(assets_list, segs):
    assets = {a.id: a for a in assets_list}
    tmp = TMP / f"{len(os.listdir(TMP))}.xml"
    write_xmeml(segs, assets, {}, str(tmp))
    return ET.parse(tmp).getroot()


def test_sequence_format_from_first_take_not_first_segment():
    take, ext = _take(), _ext()
    root = _export([take, ext], [_seg(ext), _seg(take, 1.0, 4.0)])   # external FIRST
    sc = root.find(".//video/format/samplecharacteristics")
    assert sc.findtext("width") == "1920" and sc.findtext("height") == "1080", \
        "sequence format must come from the first Take, never the first timeline segment"
    asr = root.find(".//audio/format/samplecharacteristics")
    assert asr.findtext("samplerate") == "48000", "audio rate from the Take, not the external"


def test_sequence_format_rotation_aware():
    take = _take(rotation=90)
    assert sequence_spec({take.id: take}) == (1080, 1920)
    root = _export([take], [_seg(take)])
    sc = root.find(".//video/format/samplecharacteristics")
    assert (sc.findtext("width"), sc.findtext("height")) == ("1080", "1920")


def test_timeline_wire_carries_rotation():
    from graycut.server import serialize_timeline
    take = _take(rotation=90)
    wire = serialize_timeline([_seg(take)], {take.id: take})
    assert wire["assets"][take.id]["rotation"] == 90


def test_pathurl_is_escaped_file_uri():
    d = TMP / "ext média"
    d.mkdir(exist_ok=True)
    p = d / "logo sting é.mp4"
    p.write_bytes(b"x")
    take, ext = _take(), _ext(str(p))
    root = _export([take, ext], [_seg(take, 1.0, 4.0), _seg(ext)])
    urls = [f.findtext("pathurl") for f in root.findall(".//file") if f.findtext("pathurl")]
    assert Path(p).resolve().as_uri() in urls, urls
    for u in urls:
        assert u.startswith("file://"), u
    ext_url = next(u for u in urls if "logo" in u)
    assert "%20" in ext_url and "é" not in ext_url, ext_url


def test_silent_external_emits_no_audio_and_no_dangling_links():
    take, silent = _take(), _ext("/media/silent.mp4", has_audio=False)
    root = _export([take, silent, _take("2")],
                   [_seg(take, 1.0, 4.0), _seg(silent), _seg(_take("2"), 2.0, 5.0, 1)])
    ids = {c.get("id") for c in root.findall(".//clipitem")}
    refs = {lk.findtext("linkclipref") for lk in root.findall(".//link")}
    assert refs <= ids, f"dangling link refs: {refs - ids}"
    aclips = root.findall(".//audio/track/clipitem")
    assert len(aclips) == 2, "no audio clipitem for the silent external"
    assert {c.get("id") for c in aclips} == {"clipitem-4", "clipitem-5"}, \
        "audio ids allocated independently, skipping the silent segment"
    vclips = root.findall(".//video/track/clipitem")
    assert not vclips[1].findall("link"), "silent clip's video item must not link"
    # third video clip pairs with the SECOND audio clipitem, not n+3
    refs3 = {lk.findtext("linkclipref") for lk in vclips[2].findall("link")}
    assert refs3 == {"clipitem-3", "clipitem-5"}, refs3
    silent_file = next(f for f in root.findall(".//file") if f.get("id") == f"file-{silent.id}")
    assert silent_file.find("media/audio") is None, "silent asset must carry no audio metadata"
    # audio timeline position skips OVER the silent clip's duration, no overlap
    starts = [int(c.findtext("start")) for c in aclips]
    assert starts == [0, 180], starts                    # 90f + 90f silent gap


def test_external_audio_uses_mono_channel1_idiom():
    take, ext = _take(), _ext(channels=2)
    root = _export([take, ext], [_seg(take, 1.0, 4.0), _seg(ext)])
    aclips = root.findall(".//audio/track/clipitem")
    assert len(aclips) == 2
    ec = aclips[1]
    assert ec.get("premiereChannelType") == "mono"
    st = ec.find("sourcetrack")
    assert st.findtext("mediatype") == "audio" and st.findtext("trackindex") == "1", \
        "external audio plays channel 1 (the mono center-balanced idiom)"
    ext_file = next(f for f in root.findall(".//file") if f.get("id") == f"file-{ext.id}")
    assert ext_file.findtext("media/audio/channelcount") == "2", "real channel count reported"


def test_otio_video_only_with_external():
    import opentimelineio as otio
    from graycut.export_otio import write_otio
    take, ext = _take(), _ext()
    assets = {a.id: a for a in (take, ext)}
    out = TMP / "t.otio"
    write_otio([_seg(take, 1.0, 4.0), _seg(ext)], assets, str(out))
    tl = otio.adapters.read_from_file(str(out))
    assert len(tl.tracks) == 1 and tl.tracks[0].kind == otio.schema.TrackKind.Video, \
        "OTIO stays video-only, External Clips included"
    clips = list(tl.tracks[0])
    assert len(clips) == 2
    assert clips[1].media_reference.target_url == Path(ext.path).resolve().as_uri()


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
