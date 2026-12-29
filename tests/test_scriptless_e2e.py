"""Script-free `prepare(script=None)`: derive, cache, and the user-edit escape hatch.

Runs warm off the committed fixtures/scriptless ASR cache — no media, no MLX, no
network. `ingest` is faked because the real one shells out to ffprobe/ffmpeg.

    uv run python tests/test_scriptless_e2e.py
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import asr, autoscript, cli, ingest, pipeline, trim
from graycut import qa as qa_mod
from graycut.models import Asset, normalize
from graycut.reconciler import FILLERS

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "fixtures" / "scriptless"
MANIFEST = json.loads((FIXTURE / "manifest.json").read_text())


def _assets() -> list[Asset]:
    return [Asset(id=str(i), path=e["path"], filename=e["filename"],
                  duration_s=e["duration_s"], r_frame_rate="30000/1001",
                  avg_frame_rate="30000/1001", timebase=30, width=3840, height=2160,
                  audio_sample_rate=48000, audio_channels=2, sha256=e["sha256"],
                  wav_path=f"/nonexistent/{i}.wav")
            for i, e in enumerate(MANIFEST["media"], 1)]


def _project(engines=("local",)) -> Path:
    """A bundle whose cache is pre-seeded with the fixture ASR for each engine."""
    proj = Path(tempfile.mkdtemp(prefix="scriptless-"))
    for engine in engines:
        dest = proj / "cache" / "asr" if engine == "local" else proj / "cache" / "asr" / engine
        shutil.copytree(FIXTURE / "asr", dest)
    return proj


class _Counter:
    """Counts derive_script calls without touching the real derivation."""

    def __init__(self):
        self.n = 0
        self._real = pipeline.derive_script
        self._ingest = pipeline.ingest

    def __enter__(self):
        def counted(spoken_by_asset, assets):
            self.n += 1
            return self._real(spoken_by_asset, assets)
        pipeline.derive_script = counted
        pipeline.ingest = lambda inputs, cache: _assets()
        return self

    def __exit__(self, *exc):
        pipeline.derive_script = self._real
        pipeline.ingest = self._ingest


def _prepare(proj: Path, engine="local"):
    return pipeline.prepare(None, [], str(proj), model=None, log=lambda *a: None,
                            engine=engine)


def test_cold_derive_writes_script_and_provenance():
    proj = _project()
    with _Counter() as c:
        st = _prepare(proj)
    assert c.n == 1, "cold run did not derive"

    md = (proj / "script.auto.md").read_text()
    assert md.startswith("Ok, so there are 4 letters that bring views to this channel."), md[:80]
    prov = json.loads((proj / "cache" / "autoscript.json").read_text())
    assert prov["engine"] == "local"
    assert prov["asset_shas"] == [e["sha256"] for e in MANIFEST["media"]]
    assert prov["tuning_sha"] == autoscript.tuning_hash()
    assert prov["markdown_sha"] == pipeline._text_sha(md)
    assert isinstance(prov["notes"], list)

    assert st.spans and st.tokens and st.attempts, "derived script produced no alignment"
    assert set(st.spoken_by_asset) == {a.id for a in st.assets}
    assert " ".join(s.text for s in st.spans) == " ".join(l for l in md.splitlines() if l)


def test_warm_cache_does_not_re_derive():
    proj = _project()
    with _Counter() as c:
        _prepare(proj)
        first = (proj / "script.auto.md").read_text()
        _prepare(proj)
        assert c.n == 1, "warm run re-derived"
    assert (proj / "script.auto.md").read_text() == first


def test_engine_change_re_derives():
    proj = _project(engines=("local", "elevenlabs"))
    with _Counter() as c:
        _prepare(proj)
        _prepare(proj, engine="elevenlabs")
        assert c.n == 2, "an engine change did not re-derive"
    prov = json.loads((proj / "cache" / "autoscript.json").read_text())
    assert prov["engine"] == "elevenlabs"


def test_tuning_change_re_derives():
    proj = _project()
    before = autoscript.REPEAT_SIMILARITY
    try:
        with _Counter() as c:
            _prepare(proj)
            autoscript.REPEAT_SIMILARITY = before + 5
            _prepare(proj)
            assert c.n == 2, "a tuning change did not re-derive"
    finally:
        autoscript.REPEAT_SIMILARITY = before


def _seed_model_cache(proj: Path, model: str, engine="local"):
    """The fixture ASR again, under the cache key that model owns."""
    for e in MANIFEST["media"]:
        dest = asr.asr_cache_path(proj / "cache", e["sha256"], engine, model)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(FIXTURE / "asr" / f"{e['sha256'][:16]}.json", dest)


def test_model_change_re_derives():
    proj = _project()
    _seed_model_cache(proj, "tiny")
    with _Counter() as c:
        _prepare(proj)
        pipeline.prepare(None, [], str(proj), model="tiny", log=lambda *a: None,
                         engine="local")
        assert c.n == 2, "a model change did not re-derive"
    prov = json.loads((proj / "cache" / "autoscript.json").read_text())
    assert prov["model"] == "tiny"


def test_asr_cache_is_keyed_on_the_model():
    """A re-derive under a new model must not replay the old model's words while
    the provenance claims the new one."""
    sha = MANIFEST["media"][0]["sha256"]
    cache = Path("/cache")
    assert asr.asr_cache_path(cache, sha, "local", "tiny") != \
        asr.asr_cache_path(cache, sha, "local", asr.TURBO)
    assert asr.asr_cache_path(cache, sha, "local", asr.TURBO) == \
        asr.asr_cache_path(cache, sha, "local"), "the default model moved off the legacy path"

    proj = _project()
    transcribed = []
    real = asr._raw_transcribe
    asr._raw_transcribe = lambda *a, **kw: transcribed.append(a) or {"segments": []}
    try:
        with _Counter():
            _prepare(proj)
            assert transcribed == [], "the warm fixture cache was missed"
            try:
                pipeline.prepare(None, [], str(proj), model="tiny", log=lambda *a: None)
            except ValueError:
                pass                      # the stub transcribes nothing, so nothing derives
        assert transcribed, "a model change reused the other model's cached words"
    finally:
        asr._raw_transcribe = real


def test_vocabulary_hints_reach_the_derivation_pass():
    """The derivation is where hints matter — its transcript becomes the script.
    Proven at the cache boundary: hints move the derive pass off the warm fixture
    cache, and editing them re-derives rather than replaying the old words."""
    proj = _project()
    transcribed = []
    real = asr._raw_transcribe
    asr._raw_transcribe = lambda *a, **kw: transcribed.append(a) or {"segments": []}
    try:
        with _Counter() as c:
            _prepare(proj)
            assert transcribed == [], "the warm fixture cache was missed"
            for hints in (["cmux"], ["cmux", "Herdr"]):
                try:
                    pipeline.prepare(None, [], str(proj), model=None, log=lambda *a: None,
                                     vocab=hints)
                except ValueError:
                    pass              # the stub transcribes nothing, so nothing derives
            assert len(transcribed) == 2 * len(MANIFEST["media"]), transcribed
            assert c.n == 3, "an edited vocabulary reused the derived script"
    finally:
        asr._raw_transcribe = real
    prov = json.loads((proj / "cache" / "autoscript.json").read_text())
    assert prov["vocab_key"] == "", "a refused derivation stamped its provenance"


def test_empty_derivation_is_refused_and_not_cached():
    proj = _project()
    real = pipeline.derive_script
    pipeline.derive_script = lambda spoken, assets: ("", [])
    try:
        try:
            _prepare(proj)
            raise AssertionError("an empty derivation was accepted")
        except ValueError as e:
            assert "no script could be derived" in str(e), e
    finally:
        pipeline.derive_script = real
    assert not (proj / "script.auto.md").exists(), "an empty derived script was persisted"
    assert not (proj / "cache" / "autoscript.json").exists(), "empty provenance was cached"
    with _Counter() as c:                 # the refusal did not poison the next run
        _prepare(proj)
    assert c.n == 1 and (proj / "script.auto.md").read_text().strip()


def test_non_dict_provenance_is_ignored():
    proj = _project()
    with _Counter():
        _prepare(proj)
    (proj / "cache" / "autoscript.json").write_text("[1]")
    assert pipeline.derived_script_state(str(proj))["edited"] is False
    assert pipeline.derived_notes(str(proj)) == []
    with _Counter() as c:
        _prepare(proj)
        assert c.n == 1, "provenance of the wrong shape did not force a re-derive"


def test_non_dict_notes_are_dropped():
    proj = _project()
    with _Counter():
        _prepare(proj)
    prov_path = proj / "cache" / "autoscript.json"
    prov = json.loads(prov_path.read_text())
    prov["notes"] = [1, "two", {"kind": "ambiguous_repeat", "asset_id": "1",
                                "start": 0.0, "end": 1.0, "reason": "planted"}]
    prov_path.write_text(json.dumps(prov))
    notes = pipeline.derived_notes(str(proj))
    assert notes == [prov["notes"][2]], notes


def test_notes_of_the_wrong_type_are_dropped():
    proj = _project()
    with _Counter():
        _prepare(proj)
    prov_path = proj / "cache" / "autoscript.json"
    prov = json.loads(prov_path.read_text())
    prov["notes"] = {"kind": "not a list"}
    prov_path.write_text(json.dumps(prov))
    assert pipeline.derived_notes(str(proj)) == []


def test_lost_provenance_re_derives_an_untouched_script():
    proj = _project()
    with _Counter() as c:
        _prepare(proj)
        (proj / "cache" / "autoscript.json").unlink()
        _prepare(proj)
        assert c.n == 2, "a lost provenance file froze the derived script forever"


def test_lost_provenance_is_not_a_hand_edit():
    proj = _project()
    with _Counter():
        _prepare(proj)
    (proj / "cache" / "autoscript.json").write_text("{ corrupt")
    assert pipeline.derived_script_state(str(proj))["edited"] is False
    assert pipeline.derived_notes(str(proj)) == []


def test_notes_are_withheld_once_the_script_is_edited():
    proj = _project()
    with _Counter():
        _prepare(proj)
    prov_path = proj / "cache" / "autoscript.json"
    prov = json.loads(prov_path.read_text())
    prov["notes"] = [{"kind": "ambiguous_repeat", "asset_id": "1", "start": 0.0,
                      "end": 1.0, "reason": "planted"}]
    prov_path.write_text(json.dumps(prov))
    assert len(pipeline.derived_notes(str(proj))) == 1
    (proj / "script.auto.md").write_text("The user rewrote this line by hand.\n")
    assert pipeline.derived_notes(str(proj)) == [], \
        "notes describe a derivation the edited script no longer follows"


def test_edited_script_is_used_verbatim():
    proj = _project()
    with _Counter() as c:
        _prepare(proj)
        edited = "The user rewrote this line by hand.\n\nAnd added a second one.\n"
        (proj / "script.auto.md").write_text(edited)
        st = _prepare(proj)
        assert c.n == 1, "a hand-edited script.auto.md was overwritten by a re-derive"
    assert (proj / "script.auto.md").read_text() == edited
    assert [s.text for s in st.spans] == ["The user rewrote this line by hand.",
                                          "And added a second one."]
    assert pipeline.derived_script_state(str(proj))["edited"] is True


def test_derived_script_state_reports_source():
    proj = _project()
    assert pipeline.derived_script_state(str(proj)) is None
    with _Counter():
        _prepare(proj)
    state = pipeline.derived_script_state(str(proj))
    assert state["edited"] is False and state["engine"] == "local"
    assert state["path"] == str(proj / "script.auto.md")


def test_scripted_mode_ignores_the_derived_path():
    proj = _project()
    script = proj / "script.md"
    script.write_text("Ok, so there are 4 letters that bring views to this channel.\n")
    with _Counter() as c:
        st = pipeline.prepare(str(script), [], str(proj), model=None, log=lambda *a: None)
        assert c.n == 0, "a scripted run reached the derivation path"
    assert not (proj / "script.auto.md").exists()
    assert not (proj / "cache" / "autoscript.json").exists()
    assert len(st.spans) == 1


# --- QA over a script-free render ------------------------------------------

def _cut(proj: Path):
    """The full script-free cut: derived script -> spans -> EditSegments."""
    with _Counter():
        return pipeline.build_segments(None, [], str(proj), model=None,
                                       log=lambda *a: None)


def _words_in(st, seg):
    return [t for t in st.spoken_by_asset[seg.asset_id]
            if seg.source_in_s <= (t.start + t.end) / 2 < seg.source_out_s]


def _render_transcript(st, segments) -> dict:
    """What QA's chunked Whisper would hear off the rendered cut: the spoken words
    inside each chosen window, laid end to end on the output timeline."""
    words, regions, cursor = [], [], 0.0
    for seg in segments:
        dur = seg.source_out_s - seg.source_in_s
        for t in _words_in(st, seg):
            words.append({"w": t.text,
                          "s": cursor + max(0.0, t.start - seg.source_in_s),
                          "e": cursor + min(dur, t.end - seg.source_in_s)})
        regions.append([cursor, cursor + dur])
        cursor += dur
    return {"words": words, "regions": regions, "duration": cursor}


def _seed_render(proj: Path, st, segments) -> tuple[Path, str]:
    """A stand-in MP4 plus the QA transcript cache for it, so run_qa never probes
    or transcribes anything."""
    mp4 = proj / "cut.mp4"
    mp4.write_bytes(b"stand-in for the script-free render")
    sha = hashlib.sha256(mp4.read_bytes()).hexdigest()
    cache = proj / "cache" / "qa"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / f"{sha[:16]}.json").write_text(json.dumps(_render_transcript(st, segments)))
    return mp4, sha


def test_qa_runs_on_a_script_free_render():
    proj = _project()
    st, segments, _, _, _ = _cut(proj)
    mp4, sha = _seed_render(proj, st, segments)
    (proj / "render_stamp.json").write_text(json.dumps(
        {"mp4": str(mp4), "mp4_sha": sha, "timeline_sig": qa_mod.timeline_sig(segments)}))

    rep = qa_mod.run_qa(str(mp4), st.spans, segments, str(proj), log=lambda *a: None)

    assert rep["stamp_verified"] is True
    assert rep["mp4_sha"] == sha and rep["timeline_sig"] == qa_mod.timeline_sig(segments)
    assert rep["qa_words"] > 0 and rep["loop_words_dropped"] == 0
    assert set(rep["census"]) == {"word-repeat", "phrase-repeat", "silence"}
    assert rep["census"]["silence"] == [], rep["census"]["silence"]
    cov = rep["coverage"]
    span_ids = {s.span_id for s in st.spans}
    assert 0 < cov["sentences"] <= len(st.spans)
    assert cov["spoken_in_output"] > cov["sentences"] * 0.8, cov
    assert all(m["span_id"] in span_ids for m in cov["missing"]), cov["missing"]
    assert all(m["best"] < qa_mod.FUZZY_MIN for m in cov["missing"]), cov["missing"]
    assert json.loads((proj / "qa_report.json").read_text()) == rep


def test_qa_treats_the_derived_script_as_ground_truth():
    proj = _project()
    st, segments, _, _, _ = _cut(proj)
    data = _render_transcript(st, segments)
    args = (data["words"], data["regions"])

    grounded = qa_mod.census(*args, qa_mod.script_gram_counts(st.spans),
                             qa_mod.script_adjacent_doubles(st.spans), data["duration"])
    ungrounded = qa_mod.census(*args, {}, frozenset(), data["duration"])
    flagged = sum(len(v) for v in grounded.values())
    assert flagged < sum(len(v) for v in ungrounded.values()), (grounded, ungrounded)
    assert qa_mod.script_adjacent_doubles(st.spans), "derived script legitimated nothing"


def test_derived_cut_is_trimmed_to_the_scripted_standard():
    proj = _project()
    st, segments, _, _, _ = _cut(proj)
    markers = [m for s in segments for m in s.markers]
    assert markers.count("trimmed-restart") > 0, "no false start trimmed off a derived read"

    for seg in segments:
        regions = st.regions_by_asset[seg.asset_id]
        for a, b in zip(_words_in(st, seg), _words_in(st, seg)[1:]):
            voiced = sum(max(0.0, min(b.start, r1) - max(a.end, r0)) for r0, r1 in regions)
            silent = max(0.0, b.start - a.end) - voiced
            assert silent <= trim.PAUSE_MAX_S + 1e-6, (seg.seg_id, a.text, b.text, silent)

    kept = [t for seg in segments for t in _words_in(st, seg)
            if normalize(t.text) in FILLERS]
    assert kept == [], kept
    assert (sum(s.source_out_s - s.source_in_s for s in segments)
            < 0.8 * sum(a.duration_s for a in st.assets)), "the cut kept the raw runtime"


# --- the escape hatch: an edit to script.auto.md changes the cut ------------

def _edit_target(st, segments, lines):
    """The longest derived sentence that owns exactly one clip and one script line —
    removing it has an unambiguous consequence on the timeline."""
    clips = {}
    for seg in segments:
        clips.setdefault(seg.span_id, []).append(seg)
    cands = [s for s in st.spans
             if len(clips.get(s.span_id, [])) == 1 and lines.count(s.text) == 1]
    return max(cands, key=lambda s: len(s.text.split()))


def test_an_edit_to_the_derived_script_changes_the_cut():
    proj = _project()
    st, segments, _, _, _ = _cut(proj)
    md = (proj / "script.auto.md").read_text()
    lines = [l for l in md.splitlines() if l.strip()]
    target = _edit_target(st, segments, lines)
    clip = next(s for s in segments if s.span_id == target.span_id)

    (proj / "script.auto.md").write_text(md.replace(target.text + "\n", "", 1))
    with _Counter() as c:
        st2, segments2, _, _, _ = pipeline.build_segments(None, [], str(proj), model=None,
                                                          log=lambda *a: None)
        assert c.n == 0, "the edit was overwritten by a re-derive"

    assert target.text not in {s.text for s in st2.spans}
    assert len(st2.spans) == len(st.spans) - 1
    assert len(segments2) == len(segments) - 1
    kept = [s for s in segments2 if s.asset_id == clip.asset_id
            and s.source_in_s < clip.source_out_s and s.source_out_s > clip.source_in_s]
    assert kept == [], f"the deleted sentence's audio is still in the cut: {kept}"
    before = sum(s.source_out_s - s.source_in_s for s in segments)
    after = sum(s.source_out_s - s.source_in_s for s in segments2)
    dropped = clip.source_out_s - clip.source_in_s
    assert after < before, (before, after)
    assert abs((before - after) - dropped) < 1.0, (before, after, dropped)


def test_qa_refuses_a_render_that_predates_a_script_edit():
    proj = _project()
    st, segments, _, _, _ = _cut(proj)
    mp4, sha = _seed_render(proj, st, segments)
    (proj / "render_stamp.json").write_text(json.dumps(
        {"mp4": str(mp4), "mp4_sha": sha, "timeline_sig": qa_mod.timeline_sig(segments)}))
    lines = [l for l in (proj / "script.auto.md").read_text().splitlines() if l.strip()]
    target = _edit_target(st, segments, lines)

    (proj / "script.auto.md").write_text(
        "\n".join(l for l in lines if l != target.text) + "\n")
    with _Counter():
        st2, segments2, _, _, _ = pipeline.build_segments(None, [], str(proj), model=None,
                                                          log=lambda *a: None)
    try:
        qa_mod.run_qa(str(mp4), st2.spans, segments2, str(proj), log=lambda *a: None)
        raise AssertionError("QA censused a render that predates the script edit")
    except qa_mod.QAStaleRender as e:
        assert "re-render" in str(e)


# --- CLI: --script is optional ---------------------------------------------

class _Spy:
    """Captures the kwargs a patched pipeline entry point was called with."""

    def __init__(self, module, name, ret=None):
        self.module, self.name, self.ret = module, name, ret
        self.calls = []

    def __enter__(self):
        self._real = getattr(self.module, self.name)
        def spy(*a, **kw):
            self.calls.append(kw)
            return self.ret
        setattr(self.module, self.name, spy)
        return self

    def __exit__(self, *exc):
        setattr(self.module, self.name, self._real)


class _St:
    spans = []


def _sha_by_name():
    return {Path(e["path"]).name: e["sha256"] for e in MANIFEST["media"]}


class _FakeSha:
    """Maps the fixture filenames to their manifest sha without touching media."""

    def __enter__(self):
        self._real = ingest._sha256
        table = _sha_by_name()
        ingest._sha256 = lambda p: table.get(Path(p).name, "0" * 64)
        return self

    def __exit__(self, *exc):
        ingest._sha256 = self._real


def _fixture_inputs() -> list[str]:
    return [e["path"] for e in MANIFEST["media"]]


def test_align_without_script_passes_none():
    proj = Path(tempfile.mkdtemp(prefix="cli-align-"))
    with _Spy(cli, "align", ret={"ok": True}) as spy:
        rc = cli.main(["align", "--inputs", "a.mp4",
                       "--out", str(proj / "p.xml"), "--otio", str(proj / "t.otio"),
                       "--diagnostics", str(proj / "diag")])
    assert rc == 0
    assert spy.calls[0]["script"] is None


def test_render_without_script_passes_none():
    proj = Path(tempfile.mkdtemp(prefix="cli-render-"))
    with _Spy(cli, "render_cut", ret={"ok": True}) as spy:
        rc = cli.main(["render", "--inputs", "a.mp4", "--out", str(proj / "o.mp4"),
                       "--project", str(proj)])
    assert rc == 0
    assert spy.calls[0]["script"] is None


def test_scripted_cli_still_forwards_the_script():
    proj = Path(tempfile.mkdtemp(prefix="cli-scripted-"))
    with _Spy(cli, "align", ret={"ok": True}) as spy:
        cli.main(["align", "--script", "script.md", "--inputs", "a.mp4",
                  "--out", str(proj / "p.xml"), "--otio", str(proj / "t.otio"),
                  "--diagnostics", str(proj / "diag")])
    assert spy.calls[0]["script"] == "script.md"


def test_qa_without_script_passes_none_through_a_warm_cache():
    proj = _project()
    with _FakeSha(), _Spy(pipeline, "build_segments", ret=(_St(), [], {}, None, {})) as spy, \
            _Spy(pipeline, "apply_project_edits", ret=([], None, [], [])), \
            _Spy(qa_mod, "run_qa", ret={"ok": True}):
        rc = cli.main(["qa", "--inputs", *_fixture_inputs(),
                       "--mp4", str(proj / "cut.mp4"), "--project", str(proj)])
    assert rc == 0
    assert spy.calls[0]["script"] is None


def test_qa_cold_cache_guard_still_fires_without_script():
    proj = Path(tempfile.mkdtemp(prefix="cli-qa-cold-"))
    with _FakeSha(), _Spy(pipeline, "build_segments") as spy:
        rc = cli.main(["qa", "--inputs", *_fixture_inputs(),
                       "--mp4", str(proj / "cut.mp4"), "--project", str(proj)])
    assert rc == 2, "cold ASR cache did not stop qa"
    assert spy.calls == [], "qa reached build_segments on a cold cache"


def test_align_end_to_end_without_script_writes_the_exports():
    proj = _project()
    out_xml, out_otio, diag = proj / "premiere.xml", proj / "cut.otio", proj / "diagnostics"
    with _Counter():
        rc = cli.main(["align", "--inputs", *_fixture_inputs(), "--out", str(out_xml),
                       "--otio", str(out_otio), "--diagnostics", str(diag),
                       "--project", str(proj)])
    assert rc == 0
    assert "<xmeml" in out_xml.read_text()
    assert out_otio.read_text().strip().startswith("{")
    assert list(diag.iterdir()), "no diagnostics written"
    assert (proj / "script.auto.md").exists()


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
