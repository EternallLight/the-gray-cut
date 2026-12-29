"""Lock the Premiere mono audio idiom (criterion-1 audio regression guard).

The dual-exploded-stereo idiom made Premiere import clips as the LEFT half of a
stereo pair (left-only playback). These asserts pin the verified mono idiom from
the user's own "Cmux - main" export. Run:
    uv run python tests/test_export_xmeml.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.export_xmeml import write_xmeml
from graycut.models import Asset, EditSegment, Sentence


def _asset(aid="1"):
    return Asset(id=aid, path=f"/media/{aid}.mp4", filename=f"{aid}.mp4", duration_s=90.0,
                 r_frame_rate="30/1", avg_frame_rate="2181600/72721", timebase=30,
                 width=1920, height=1080, audio_sample_rate=48000, audio_channels=1,
                 sha256="x")


def _build():
    assets = {"1": _asset("1"), "2": _asset("2")}
    segs = [
        EditSegment(asset_id="1", span_id=0, source_in_s=1.0, source_out_s=4.0,
                    handle_before_ms=300, handle_after_ms=400, confidence=0.9, markers=[]),
        EditSegment(asset_id="2", span_id=1, source_in_s=2.0, source_out_s=5.0,
                    handle_before_ms=300, handle_after_ms=600, confidence=0.4,
                    markers=["ad-lib"]),
    ]
    spans = {0: Sentence(0, 0, 0, 3, text="one"), 1: Sentence(1, 0, 3, 6, text="two")}
    tmp = Path(tempfile.mkdtemp()) / "p.xml"
    write_xmeml(segs, assets, spans, str(tmp))
    return ET.parse(tmp).getroot(), len(segs)


def test_single_mono_audio_track_centered():
    root, n = _build()
    atracks = root.findall(".//audio/track")
    assert len(atracks) == 1, "exactly one mono audio track (not exploded stereo)"
    t = atracks[0]
    assert t.get("premiereTrackType") == "Mono"
    assert t.get("totalExplodedTrackCount") == "1"
    assert t.get("currentExplodedTrackIndex") == "0"
    assert t.get("PannerCurrentValue") == "0.5" and t.get("PannerName") == "Balance"
    assert t.findtext("outputchannelindex") == "1"


def test_no_stereo_anywhere():
    root, _ = _build()
    xml = ET.tostring(root, encoding="unicode")
    assert "premiereTrackType=\"Stereo\"" not in xml
    assert "premiereChannelType=\"stereo\"" not in xml


def test_audio_clipitems_are_mono_sourcetrack_1():
    root, n = _build()
    clips = root.findall(".//audio/track/clipitem")
    assert len(clips) == n
    for c in clips:
        assert c.get("premiereChannelType") == "mono"
        st = c.find("sourcetrack")
        assert st.findtext("mediatype") == "audio"
        assert st.findtext("trackindex") == "1", "verified: mono clip -> source track 1, not 0"


def test_master_format_block_absent_for_stereo_master():
    # Premiere defaults an ABSENT outputs block to a STEREO master (two meters); its own
    # export of the block is lossy — numOutputChannels=1 + two mono groups reimports as mono.
    root, _ = _build()
    assert root.find(".//audio/outputs") is None
    assert root.find(".//audio/numOutputChannels") is None


def test_video_audio_linked_pairs():
    root, n = _build()
    vclips = root.findall(".//video/track/clipitem")
    for i, c in enumerate(vclips, 1):
        refs = {(lk.findtext("linkclipref"), lk.findtext("mediatype")) for lk in c.findall("link")}
        assert (f"clipitem-{i}", "video") in refs
        assert (f"clipitem-{n + i}", "audio") in refs, "each video clip links its audio clip"


def test_section_nests_wrap_v1_and_its_audio():
    assets = {"1": _asset("1")}
    segs = [EditSegment(asset_id="1", span_id=i, source_in_s=i * 10.0, source_out_s=i * 10.0 + 2,
                        handle_before_ms=0, handle_after_ms=0, confidence=0.9, markers=[])
            for i in range(4)]
    out = Path(tempfile.mkdtemp()) / "nest.xml"
    write_xmeml(segs, assets, {}, str(out), nests=[range(1, 3)])
    seq = ET.parse(out).getroot().find("sequence")
    video = seq.findall("./media/video/track/clipitem")
    audio = seq.findall("./media/audio/track/clipitem")
    assert [c.findtext("name") for c in video] == ["1.mp4", "1", "1.mp4"]
    assert [c.findtext("name") for c in audio] == ["1.mp4", "1", "1.mp4"]
    assert [(c.findtext("start"), c.findtext("end")) for c in video] == [("0", "60"), ("60", "180"), ("180", "240")]
    nest = video[1].find("sequence")
    assert nest.findtext("name") == "1" and nest.findtext("duration") == "120"
    assert audio[1].find("sequence").get("id") == nest.get("id") and len(audio[1].find("sequence")) == 0
    inner_video = nest.findall("./media/video/track/clipitem")
    inner_audio = nest.findall("./media/audio/track/clipitem")
    assert [(c.findtext("start"), c.findtext("end")) for c in inner_video] == [("0", "60"), ("60", "120")]
    assert len(inner_audio) == 2 and nest.find("./media/audio/track").get("premiereTrackType") == "Mono"
    for clips in ((video, audio), (inner_video, inner_audio)):
        ordinal = {c.get("id"): i for track in clips for i, c in enumerate(track, 1)}
        for c in clips[0] + clips[1]:
            for link in c.findall("link"):
                assert link.findtext("clipindex") == str(ordinal[link.findtext("linkclipref")])


def _flow(spans, *, asset="2"):
    return [EditSegment(asset_id="1" if i < 3 else asset, span_id=i, source_in_s=t0, source_out_s=t1,
                        handle_before_ms=0, handle_after_ms=0, confidence=0.9,
                        markers=["ad-lib"] if i == 1 else [])
            for i, (t0, t1) in enumerate(spans)]


def _write(segs, **kw):
    out = Path(tempfile.mkdtemp()) / "flow.xml"
    write_xmeml(segs, {"1": _asset("1"), "2": _asset("2")}, {1: Sentence(1, 0, 0, 1, text="two")},
                str(out), **kw)
    return ET.parse(out).getroot().find("sequence")


def _cuts(clips):
    return [(c.findtext("name"), c.findtext("start"), c.findtext("end"), c.findtext("in"), c.findtext("out"))
            for c in clips]


def test_butted_sentences_export_as_one_clip_pair():
    seq = _write(_flow([(1.0, 2.0), (2.0, 3.5), (3.5, 4.0), (1.0, 2.0)]))
    video = seq.findall("./media/video/track/clipitem")
    audio = seq.findall("./media/audio/track/clipitem")
    assert _cuts(video) == _cuts(audio) == [("1.mp4", "0", "90", "30", "120"), ("2.mp4", "90", "120", "30", "60")]
    assert [m.findtext("in") for m in seq.findall("marker")] == ["30"]
    assert seq.findtext("duration") == "120"


def test_different_assets_never_merge():
    seq = _write(_flow([(1.0, 2.0), (2.0, 3.5), (3.5, 4.0), (4.0, 5.0)]))
    names = [c.findtext("name") for c in seq.findall("./media/video/track/clipitem")]
    assert names == ["1.mp4", "2.mp4"]


def test_nest_boundary_splits_a_run():
    seq = _write(_flow([(1.0, 2.0), (2.0, 3.5), (3.5, 4.0), (4.0, 5.0)], asset="1"), nests=[range(1, 3)])
    video = seq.findall("./media/video/track/clipitem")
    assert [c.findtext("name") for c in video] == ["1.mp4", "1", "1.mp4"]
    assert [(c.findtext("start"), c.findtext("end")) for c in video] == [("0", "30"), ("30", "90"), ("90", "120")]
    assert _cuts(video[1].findall("./sequence/media/video/track/clipitem")) == [("1.mp4", "0", "60", "60", "120")]


def test_markers_survive():
    root, _ = _build()
    names = [m.findtext("name") for m in root.findall(".//sequence/marker")]
    assert "ad-lib" in names


def test_partial_write_failure_preserves_previous_export():
    with tempfile.TemporaryDirectory() as directory:
        out = Path(directory) / "cut.xml"
        write_xmeml([], {}, {}, str(out))
        previous = out.read_bytes()
        child = subprocess.run(
            [sys.executable, "-c", """
import resource
import signal
import sys
from graycut.export_xmeml import write_xmeml

resource.setrlimit(resource.RLIMIT_FSIZE, (128, 128))
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
try:
    write_xmeml([], {}, {}, sys.argv[1])
except OSError as error:
    print(error)
else:
    raise AssertionError("XML export did not report the failed write")
""", str(out)], capture_output=True, text=True, check=True,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")})
        assert "File too large" in child.stdout, child.stdout
        assert out.read_bytes() == previous, "failed export must preserve the previous XML bytes"
        assert ET.parse(out).getroot().tag == "xmeml"
        assert list(Path(directory).iterdir()) == [out], "failed export must clean temporary files"


def test_replace_failure_preserves_previous_export():
    with tempfile.TemporaryDirectory() as directory:
        out = Path(directory) / "cut.xml"
        write_xmeml([], {}, {}, str(out))
        previous = out.read_bytes()
        with patch.object(Path, "replace", side_effect=OSError("replace failed")):
            try:
                write_xmeml([], {}, {}, str(out))
            except OSError as error:
                assert str(error) == "replace failed"
            else:
                raise AssertionError("XML export did not report the failed replace")
        assert out.read_bytes() == previous
        assert ET.parse(out).getroot().tag == "xmeml"
        assert list(Path(directory).iterdir()) == [out]


def test_successful_replacement_preserves_xml_encoding_and_cleans_staging():
    with tempfile.TemporaryDirectory() as directory:
        out = Path(directory) / "nested" / "cut.xml"
        out.parent.mkdir()
        out.write_bytes(b"old export")
        assets = {"1": _asset()}
        assets["1"].filename = "Тест.mp4"
        segment = EditSegment(asset_id="1", span_id=None, source_in_s=0, source_out_s=2,
                              handle_before_ms=0, handle_after_ms=0, confidence=1, markers=[])
        write_xmeml([segment], assets, {}, str(out))
        contents = out.read_bytes()
        assert contents.startswith(b"<?xml version='1.0' encoding='utf-8'?>\n<xmeml")
        assert "Тест.mp4".encode("utf-8") in contents
        assert ET.parse(out).findtext(".//video/track/clipitem/name") == "Тест.mp4"
        assert list(out.parent.iterdir()) == [out]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
