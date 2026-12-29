from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, replace
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import pipeline
from graycut.ai_provider import ProviderError
from graycut.asr import TURBO, asr_cache_path, transcribe
from graycut.autoscript import (_derive, anchor_spans, derive_script, heading_lines, place_errors,
                                retold_ids, retold_markdown)
from graycut.broll_sections import parse_sections
from graycut.models import Asset, SpokenToken
from graycut.review import assemble
from graycut.script_norm import normalize_script
from graycut.server import serialize_timeline
from test_scriptless_e2e import FIXTURE, ROOT, _assets, _project

AUDIO = ROOT / ".graycut-run-scriptless" / "cache" / "audio"
TOL_S = 1.0 / 30 + 1e-6
AI = {"provider": "claude", "model": "fake-model"}
NO_MODEL = {"provider": "claude", "model": ""}
GUIDE = "\n".join([
    "# Hook",
    "Caveman mode makes the model talk like a caveman.",
    "",
    "<!-- a note to self",
    "# Not a heading",
    "-->",
    "## Setup",
    "Install it in one minute.",
    "",
    "```",
    "# Not a heading either",
    "```",
    "",
    "## Demo",
    "Watch it answer.",
    "",
    "# Sources",
    "- https://example.com",
    "",
])


def said(words: str, t0: float, first_idx: int = 0, asset_id: str = "1") -> list[SpokenToken]:
    return [SpokenToken(idx=first_idx + n, asset_id=asset_id, start=t0 + n * 0.3, end=t0 + n * 0.3 + 0.25,
                        text=" " + word, confidence=0.9) for n, word in enumerate(words.split())]


def narration(markdown: str) -> list[str]:
    return [line for line in markdown.splitlines() if line and not line.startswith(("#", "<!--"))]


def fixture_spoken():
    assets = _assets()
    return assets, {a.id: transcribe(a.id, "", a.sha256, "", FIXTURE)[0] for a in assets}


class _Fakes:
    def __init__(self, answers=(), assets=None, error=None):
        self.answers, self.assets, self.error, self.replies = answers, assets or _assets(), error, []
        self.prompt = None

    def __enter__(self):
        self._real = pipeline.run_provider, pipeline.ingest

        def provider(name, prompt, tools, call, **options):
            if self.error:
                raise self.error
            self.prompt = prompt
            for sections in self.answers:
                self.replies.append(json.loads(call("place", {"sections": sections})["content"][0]["text"]))
            return {}
        pipeline.run_provider = provider
        pipeline.ingest = lambda inputs, cache, cancel=None: self.assets
        return self

    def __exit__(self, *exc):
        pipeline.run_provider, pipeline.ingest = self._real


def retell(proj: Path, guide_md: str, ai=AI, model=None, engine="local") -> str:
    guide = proj / "script.md"
    guide.write_text(guide_md)
    return pipeline.retell_script(str(guide), [], str(proj), model, engine, (), ai, log=lambda *a: None)


def test_retold_file_keeps_every_heading_over_the_kept_sentences():
    sentences = [said("Before we start.", 0.0), said("So here is the thing about caveman mode.", 5.0),
                 said("It cuts the noise.", 8.0), said("Hold on, my coffee.", 12.0),
                 said("You lose nothing.", 20.0), said("Now watch the demo.", 40.0)]
    retold = retold_markdown(GUIDE, sentences, [{"heading": -1, "keep": [0]}, {"heading": 0, "keep": [1, 2, 4]},
                                                {"heading": 2, "keep": [5]}])
    assert retold == ("<!-- graycut:retold 0 1 2 4 5 -->\n"
                      "Before we start.\n\n"
                      "# Hook\n"
                      "So here is the thing about caveman mode.\n"
                      "It cuts the noise.\n\n"
                      "You lose nothing.\n\n"
                      "## Setup\n\n"
                      "## Demo\n"
                      "Now watch the demo.\n\n"
                      "# Sources\n"), retold
    assert retold_ids(retold) == [0, 1, 2, 4, 5]
    assert retold_ids(GUIDE) is None


def test_retold_sections_carry_the_guide_section_ids():
    sentences = [said("So here is the thing.", 0.0), said("Now watch the demo.", 40.0)]
    retold = retold_markdown(GUIDE, sentences, [{"heading": 0, "keep": [0]}, {"heading": 2, "keep": [1]}])
    guide_ids = {s.title: s.id for s in parse_sections(GUIDE, normalize_script(GUIDE)[0])}
    assert guide_ids == {"Hook": "section:0", "Setup": "section:0/1", "Demo": "section:0/2"}, guide_ids
    sections = parse_sections(retold, normalize_script(retold)[0])
    assert {s.title: s.id for s in sections} == {"Hook": "section:0", "Demo": "section:0/2"}, sections
    assert [list(s.span_texts.values()) for s in sections] == [["So here is the thing."], ["Now watch the demo."]]


def test_every_kind_of_bad_placement_is_refused_with_a_message():
    headings = heading_lines(GUIDE)
    assert headings == ["# Hook", "## Setup", "## Demo", "# Sources"], headings
    bad = [
        ({"heading": 0, "keep": [0]}, "sections must be a list"),
        (["Hook"], "needs a heading number"),
        ([{"heading": 0}], "needs a heading number"),
        ([{"heading": "0", "keep": [0]}], "needs a heading number"),
        ([{"heading": 0, "keep": [1.0]}], "needs a heading number"),
        ([{"heading": 0, "keep": [True]}], "needs a heading number"),
        ([{"heading": 4, "keep": [0]}], "there is no heading 4"),
        ([{"heading": -2, "keep": [0]}], "there is no heading -2"),
        ([{"heading": 1, "keep": [0]}, {"heading": 0, "keep": [1]}], "heading 0 must come after heading 1"),
        ([{"heading": 1, "keep": [0]}, {"heading": 1, "keep": [1]}], "heading 1 must come after heading 1"),
        ([{"heading": 3, "keep": [0]}], "'# Sources' is spoken"),
        ([{"heading": 0, "keep": [5]}], "there is no sentence 5"),
        ([{"heading": 0, "keep": [-1]}], "there is no sentence -1"),
        ([{"heading": 0, "keep": [2]}, {"heading": 1, "keep": [1]}], "sentence 1 must come after sentence 2"),
        ([{"heading": 0, "keep": [1, 1]}], "sentence 1 must come after sentence 1"),
        ([], "keep at least one sentence"),
        ([{"heading": 0, "keep": []}], "keep at least one sentence"),
    ]
    for answer, message in bad:
        errors = place_errors(answer, 5, headings)
        assert any(message in error for error in errors), (answer, errors)
    assert place_errors([{"heading": -1, "keep": [0]}, {"heading": 0, "keep": [1, 2]},
                         {"heading": 2, "keep": [4]}, {"heading": 3, "keep": []}], 5, headings) == []


def _two_tellings():
    texts = ["Welcome to the channel.", "Caveman mode cuts the noise.", "Then I talked about lunch for a while.",
             "Caveman mode cuts the noise.", "Thanks for watching today."]
    spoken, at = [], 0.0
    for text in texts:
        spoken += said(text, at, len(spoken))
        at += 40.0
    asset = Asset("1", "/nonexistent/1.mp4", "1.mp4", 300.0, "30/1", "30/1", 30, 1920, 1080, 48000, 1, "a" * 64)
    sentences = _derive({"1": spoken}, [asset])[0]
    assert [" ".join(t.text.strip() for t in s) for s in sentences] == texts, "the setup lost a sentence"
    return sentences, {"1": spoken}, [asset]


def test_marked_sentences_are_pinned_to_the_kept_telling():
    sentences, spoken, assets = _two_tellings()
    retold = retold_markdown("# Hook\nWritten.\n", sentences, [{"heading": 0, "keep": [0, 3, 4]}])
    spans, tokens = normalize_script(retold)
    assert [s.text for s in spans] == ["Welcome to the channel.", "Caveman mode cuts the noise.",
                                       "Thanks for watching today."]
    anchors = anchor_spans(retold, tokens, spoken, assets)
    kept, dropped = sentences[3], sentences[1]
    assert anchors[1][0] == ("1", kept[0].idx, kept[-1].idx + 1), (anchors[1], dropped[0].idx)
    assert anchors[0][0] == ("1", 0, 4) and anchors[2][0] == ("1", sentences[4][0].idx, sentences[4][-1].idx + 1)


def test_a_hand_edit_removes_the_pins():
    sentences, spoken, assets = _two_tellings()
    retold = retold_markdown("# Hook\nWritten.\n", sentences, [{"heading": 0, "keep": [0, 3, 4]}])
    for edited in (retold.replace("cuts the noise", "cuts the clutter"),
                   retold.replace("Welcome to the channel.\n", ""),
                   retold.replace("0 3 4", "0 2 4")):
        assert edited != retold
        assert anchor_spans(edited, normalize_script(edited)[1], spoken, assets) == {}, edited
    renamed = retold.replace("# Hook", "# Opening")
    assert anchor_spans(renamed, normalize_script(renamed)[1], spoken, assets), "a heading edit lost the pins"


def test_keep_everything_gives_the_derived_narration():
    assets, spoken = fixture_spoken()
    derived, _ = derive_script(spoken, assets)
    n = len(_derive(spoken, assets)[0])
    cut = n // 3
    proj = _project()
    with _Fakes([[{"heading": -1, "keep": list(range(cut))}, {"heading": 0, "keep": list(range(cut, 2 * cut))},
                  {"heading": 2, "keep": list(range(2 * cut, n))}]]):
        retold = Path(retell(proj, GUIDE)).read_text()
    assert narration(retold) == [line for line in derived.splitlines() if line], "keep-all changed the words"
    assert retold_ids(retold) == list(range(n))
    assert [line for line in retold.splitlines() if line.startswith("#")] == heading_lines(GUIDE)


def test_a_bad_answer_is_sent_back_and_the_last_valid_one_is_written():
    assets, spoken = fixture_spoken()
    n = len(_derive(spoken, assets)[0])
    first, last = [{"heading": 0, "keep": list(range(n))}], [{"heading": 0, "keep": list(range(1, n))}]
    proj = _project()
    with _Fakes([[{"heading": 9, "keep": [0]}], first, last, [{"heading": 0, "keep": [n]}]]) as fakes:
        path = retell(proj, GUIDE)
    assert path == str(proj / "script.retold.md")
    assert [reply["valid"] for reply in fakes.replies] == [False, True, True, False], fakes.replies
    assert "there is no heading 9" in fakes.replies[0]["errors"][0], fakes.replies[0]
    assert retold_ids(Path(path).read_text()) == list(range(1, n))


def test_only_bad_answers_raise_and_write_nothing():
    proj = _project()
    for answers in ([[{"heading": 9, "keep": [0]}], []], []):
        with _Fakes(answers):
            try:
                retell(proj, GUIDE)
                raise AssertionError("a run without a valid answer was accepted")
            except ValueError as exc:
                assert "no retold script was written" in str(exc), exc
        assert not (proj / "script.retold.md").exists()


def test_a_missing_model_fails_before_any_work():
    proj = _project()
    for ai in ({"provider": "claude", "model": ""}, {"provider": "claude", "model": "  "}, {"provider": "claude"}, {}):
        with _Fakes(error=AssertionError("the provider was called")):
            pipeline.ingest = lambda *a: (_ for _ in ()).throw(AssertionError("the takes were read"))
            try:
                retell(proj, GUIDE, ai)
                raise AssertionError("a run without a model was accepted")
            except ValueError as exc:
                assert "Choose an AI model" in str(exc), exc
    assert not (proj / "script.retold.md").exists()


def test_a_provider_failure_is_reported_as_an_ai_failure():
    proj = _project()
    with _Fakes(error=ProviderError("You have hit your usage limit", "usage_limit")):
        try:
            retell(proj, GUIDE)
            raise AssertionError("a provider failure was swallowed")
        except RuntimeError as exc:
            assert "The AI could not sort the takes: You have hit your usage limit" in str(exc), exc
            assert getattr(exc, "kind", None) is None, "the failure would be reported as a transcription failure"
    assert not (proj / "script.retold.md").exists()


def test_takes_without_speech_never_reach_the_ai():
    proj = _project()
    real = pipeline.transcribe
    pipeline.transcribe = lambda *a, **kw: ([], [])
    try:
        with _Fakes(error=AssertionError("the provider was called")):
            try:
                retell(proj, GUIDE)
                raise AssertionError("silent takes were accepted")
            except ValueError as exc:
                assert "no speech to sort" in str(exc), exc
    finally:
        pipeline.transcribe = real


def _sort(proj: Path, keep, guide_md=GUIDE, assets=None, **options) -> Path:
    with _Fakes([[{"heading": 0, "keep": keep}]], assets=assets) as fakes:
        path = Path(retell(proj, guide_md, **options))
    assert len(fakes.replies) == 1, "the AI was not called"
    assert retold_ids(path.read_text()) == keep
    return path


def _keep_file(proj: Path, guide_md=GUIDE, assets=None, **options):
    path, real = proj / "script.retold.md", pipeline.transcribe
    before = path.read_bytes(), path.stat().st_mtime_ns
    pipeline.transcribe = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("the takes were transcribed again"))
    try:
        with _Fakes(assets=assets, error=AssertionError("the AI was called again")):
            assert retell(proj, guide_md, **options) == str(path)
    finally:
        pipeline.transcribe = real
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before, "the retold file was written again"


def _other_takes():
    takes = _assets()
    return {"reordered": takes[::-1], "removed": takes[:-1], "added": [*takes, replace(takes[0], id="9")],
            "replaced": [*takes[:-1], replace(takes[-1], sha256=takes[0].sha256)]}


def test_nothing_changed_keeps_the_retold_file():
    proj = _project()
    _sort(proj, [0])
    _keep_file(proj)
    _keep_file(proj, ai=NO_MODEL)


def test_the_app_keeps_a_hosted_engine_file_the_cli_sorted():
    proj = _project(("elevenlabs",))
    _sort(proj, [0], engine="elevenlabs", model=TURBO)
    _keep_file(proj, engine="elevenlabs", model=None)


def test_changed_takes_are_sorted_again():
    for change, takes in _other_takes().items():
        proj = _project()
        _sort(proj, [0])
        try:
            _sort(proj, [0, 1], assets=takes)
        except AssertionError as exc:
            raise AssertionError(f"takes {change}: {exc}") from exc
        _keep_file(proj, assets=takes)


def test_a_changed_script_is_sorted_again():
    proj = _project()
    _sort(proj, [0])
    renamed = GUIDE.replace("## Demo", "## The demo")
    assert "## The demo" in _sort(proj, [0, 1], renamed).read_text()
    _sort(proj, [0, 1, 2], renamed.replace("Watch it answer.", "Watch it talk."))


def test_a_hand_edited_retold_file_is_kept():
    proj = _project()
    path = _sort(proj, [0])
    path.write_text(path.read_text() + "\nA line I added.\n")
    _keep_file(proj)
    for takes in _other_takes().values():
        _keep_file(proj, "# Another script\n", takes, ai=NO_MODEL)


def test_stale_takes_without_a_model_ask_for_one():
    proj = _project()
    path = _sort(proj, [0])
    before = path.read_bytes()
    with _Fakes(assets=_other_takes()["reordered"], error=AssertionError("the provider was called")):
        try:
            retell(proj, GUIDE, NO_MODEL)
            raise AssertionError("a new sort without a model was accepted")
        except ValueError as exc:
            assert "Choose an AI model" in str(exc), exc
    assert path.read_bytes() == before


def test_a_stop_between_the_two_writes_is_not_a_hand_edit():
    proj = _project()
    _sort(proj, [0])
    real = pipeline.atomic_write

    def stopped(path, data):
        if Path(path).suffix == ".json":
            raise OSError("stopped")
        real(path, data)
    pipeline.atomic_write = stopped
    try:
        _sort(proj, [0, 1], "# New script\n")
        raise AssertionError("the run was not stopped")
    except OSError:
        pass
    finally:
        pipeline.atomic_write = real
    assert retold_ids((proj / "script.retold.md").read_text()) == [0, 1]
    _sort(proj, [0, 1, 2], "# Newer script\n")


def _cut(proj: Path, script, assets):
    with _Fakes(assets=assets):
        return pipeline.build_segments(script, [], str(proj), model=None, log=lambda *a: None)


def _keep_all_under_one_heading(proj: Path) -> str:
    assets, spoken = fixture_spoken()
    n = len(_derive(spoken, assets)[0])
    with _Fakes([[{"heading": 0, "keep": list(range(n))}]]):
        return retell(proj, "# The whole talk\nWritten words.\n")


def _ranges(segments):
    return [(s.span_id, s.asset_id, s.source_in_s, s.source_out_s) for s in segments]


def test_a_retold_script_is_pinned_like_the_derived_one():
    retold_proj, derived_proj = _project(), _project()
    st, segments, _, _, _ = _cut(retold_proj, _keep_all_under_one_heading(retold_proj), _assets())
    free, free_segments, _, _, _ = _cut(derived_proj, None, _assets())
    assert st.retold and not free.retold
    assert st.anchors and st.anchors == free.anchors, "the retold sentences lost their pins"
    assert _ranges(segments) == _ranges(free_segments)


def test_a_keep_all_retold_cut_matches_the_scriptless_golden():
    assets = [replace(a, wav_path=str(AUDIO / f"{a.sha256}.16k.wav")) for a in _assets()]
    if not all(Path(a.wav_path).exists() for a in assets):
        print(f"SKIP: no scriptless audio cache in {AUDIO}")
        return
    proj = _project()
    _, segments, span_by_id, _, _ = _cut(proj, _keep_all_under_one_heading(proj), assets)
    golden = json.loads((FIXTURE / "golden_segments.json").read_text())
    assert len(segments) == len(golden["segments"]), (len(segments), len(golden["segments"]))
    for seg, want in zip(segments, golden["segments"]):
        assert (seg.span_id, seg.asset_id) == (want["span_id"], want["asset_id"]), (seg, want)
        assert abs(seg.source_in_s - want["source_in_s"]) <= TOL_S, (seg, want)
        assert abs(seg.source_out_s - want["source_out_s"]) <= TOL_S, (seg, want)
    assert sorted(set(span_by_id) - {s.span_id for s in segments}) == golden["uncovered_span_ids"]


SIX = [("1", 0.0, "Welcome back to the channel."), ("1", 4.0, "Today I test a small robot."),
       ("1", 6.5, "Wait where is my coffee."), ("1", 12.0, "The robot follows a black line."),
       ("2", 0.0, "Now it carries a full cup."), ("2", 5.0, "Subscribe for the next build.")]


def _told(sentences):
    proj, assets = _project(()), []
    for asset_id in dict.fromkeys(aid for aid, _, _ in sentences):
        asset = replace(_assets()[0], id=asset_id, sha256=asset_id * 64, duration_s=300.0)
        words = [{"word": t.text, "start": t.start, "end": t.end, "probability": 0.9}
                 for aid, at, text in sentences if aid == asset_id for t in said(text, at)]
        cache = asr_cache_path(proj / "cache", asset.sha256)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"segments": [{"words": words}]}))
        assets.append(asset)
    return proj, assets


def _review(proj: Path, assets):
    st, segments, _, _, _ = _cut(proj, str(proj / "script.retold.md"), assets)
    spans = [{"span_id": s.span_id, "text": s.text} for s in st.spans]
    return assemble(serialize_timeline(segments, st.by_id)["segments"], spans, [], set(),
                    derived_notes=pipeline.retold_notes(str(proj), st.assets))["items"]


def _left_out(proj: Path, assets):
    return [(i["text"], i["detail"], i["ids"]) for i in _review(proj, assets) if i["kind"] == "left-out"]


def test_review_lists_the_sentences_the_ai_left_out():
    proj, assets = _told(SIX)
    _sort(proj, [0, 1, 3, 4], assets=assets)
    assert _left_out(proj, assets) == [("Wait where is my coffee.", "take 1 · 6.5–8.0s", [2]),
                                       ("Subscribe for the next build.", "take 2 · 5.0–6.5s", [5])]


def test_left_out_neighbours_share_one_item():
    proj, assets = _told(SIX)
    _sort(proj, [0, 3, 4, 5], assets=assets)
    assert _left_out(proj, assets) == [
        ("Today I test a small robot. Wait where is my coffee.", "take 1 · 4.0–8.0s", [1, 2])]
    [note] = json.loads((proj / "cache/retold.json").read_text())["notes"]
    assert note["words"] == [[4.125, 4.425, 4.725, 5.025, 5.325, 5.625], [6.625, 6.925, 7.225, 7.525, 7.825]]


def test_a_pause_a_kept_sentence_or_a_new_take_splits_the_items():
    proj, assets = _told([*SIX[:3], ("1", 8.2, "Good."), ("1", 8.8, "The robot follows a black line."), *SIX[4:]])
    _sort(proj, [0, 3], assets=assets)
    assert [ids for _, _, ids in _left_out(proj, assets)] == [[1, 2], [4], [5], [6]]


def test_a_close_repeat_the_ai_never_saw_is_listed():
    for again in ("Today I test a small robot.", "Today I test the small robot."):
        proj, assets = _told([*SIX[:2], ("1", 9.0, again), *SIX[3:]])
        with _Fakes([[{"heading": 0, "keep": [0, 1, 2, 3, 4]}]], assets=assets) as fakes:
            retell(proj, GUIDE)
        assert fakes.prompt.count("small robot") == 1 and again in fakes.prompt
        plays = " · plays in the cut" if again == SIX[1][2] else ""
        assert _left_out(proj, assets) == [("Today I test a small robot.", "take 1 · 4.0–5.8s" + plays, [])], again


def test_an_um_cut_out_of_a_played_sentence_does_not_count():
    proj, assets = _told([SIX[0], ("1", 4.0, "Um I test robots."), ("1", 9.0, "I test robots."), *SIX[3:]])
    _sort(proj, [0, 1, 2, 3, 4], assets=assets)
    assert _left_out(proj, assets) == [("Um I test robots.", "take 1 · 4.0–5.2s · plays in the cut", [])]


def test_a_sentence_broken_off_and_started_again_is_not_listed():
    proj, assets = _told([*SIX[:1], ("1", 4.0, "Today I test a Today I test a small robot. Um."), *SIX[3:]])
    _sort(proj, [0, 1, 2, 3, 4], assets=assets)
    assert _left_out(proj, assets) == []


def test_a_repeat_next_to_a_left_out_sentence_stays_its_own_item():
    proj, assets = _told([*SIX[:3], ("1", 9.0, "Today I test the small robot."), *SIX[4:]])
    _sort(proj, [0, 2, 3, 4], assets=assets)
    assert [(text, ids) for text, _, ids in _left_out(proj, assets)] == [
        ("Today I test a small robot.", []), ("Wait where is my coffee.", [1])]


def test_an_item_says_when_its_words_play_in_the_cut():
    def time_of(sentences, *played, take="1"):
        note = {"kind": "left_out", "asset_id": "1", "start": 4.0, "end": 9.5,
                "reason": "A robot.", "ids": [], "words": sentences}
        segments = [{"span_id": n, "seg_id": str(n), "asset_id": take, "source_in": {"num": lo, "den": 10},
                     "source_out": {"num": hi, "den": 10}, "timeline_start": {"num": 10 * n, "den": 10}}
                    for n, (lo, hi) in enumerate(played)]
        [item] = assemble(segments, [], [], set(), derived_notes=[note])["items"]
        assert item["detail"].endswith("plays in the cut") == (item["at_s"] is not None), item
        return item["at_s"]
    one = [[4.0, 4.5, 5.0, 5.5, 6.0]]
    assert time_of(one, (37, 63)) == time_of(one, (42, 63)) == 0.0
    assert time_of(one, (10, 40), (40, 63)) == time_of(one, (10, 20), (38, 52), (54, 63)) == 1.0
    for played in ([(10, 43)], [(37, 50)], [(50, 63)], [(37, 45), (55, 63)], [(37, 52), (38, 53)], [(63, 90)], []):
        assert time_of(one, *played) is None, played
    assert time_of(one, (37, 63), take="2") is None
    three = [[4.0, 5.0], [6.5, 7.5], [8.5, 9.5]]
    assert time_of(three, (37, 62), (64, 81), (83, 99)) == 0.0
    assert time_of(three, (37, 62), (83, 99)) is None
    paused = [[4.0, 4.3, 9.0, 9.3]]
    assert time_of(paused, (37, 45), (88, 95)) == 0.0
    only_um = []
    assert time_of([only_um, *one], (37, 63)) == 0.0
    assert time_of([only_um], (37, 63)) is None


def test_a_whole_take_dropped_before_the_ai_is_listed():
    proj, assets = _told([("1", 0.0, "Today I test a small robot."), ("1", 4.0, "It follows a black line."),
                          ("2", 0.0, "Today I test a small robot."), ("2", 4.0, "It follows a black line."),
                          ("2", 9.0, "Now it carries a full cup.")])
    _sort(proj, [0, 1, 2], assets=assets)
    items = [i for i in _review(proj, assets) if i["kind"] in ("abandoned-take", "left-out")]
    assert [(i["kind"], i["text"]) for i in items] == [("abandoned-take", "take 1 · 0.0–5.5s")], items
    assert items[0]["detail"].startswith("a later take says every sentence again"), items


def test_a_near_repeat_the_ai_judged_is_not_called_kept():
    proj, assets = _told([("1", 0.0, "The reconciliation can grind for hours."), ("1", 4.0, "The reconciliation stalls."),
                          ("1", 9.0, "Now it carries a full cup.")])
    [note] = _derive({"1": transcribe("1", "", assets[0].sha256, "", proj / "cache")[0]}, assets)[2]
    assert note.kind == "ambiguous_repeat"
    _sort(proj, [0, 2], assets=assets)
    assert {i["kind"] for i in _review(proj, assets)} & {"ambiguous-repeat", "left-out"} == {"left-out"}


def _forget_notes(proj: Path) -> dict:
    path = proj / "cache" / "retold.json"
    saved = json.loads(path.read_text())
    path.write_text(json.dumps({k: v for k, v in saved.items() if k != "notes"}))
    return saved


def test_an_older_project_gets_its_notes_without_the_ai():
    proj, assets = _told(SIX)
    _sort(proj, [0, 1, 3, 4], assets=assets)
    listed, saved = _left_out(proj, assets), _forget_notes(proj)
    assert pipeline.retold_notes(str(proj), assets) == []
    with _Fakes(assets=assets, error=AssertionError("the AI was called")):
        path = retell(proj, GUIDE, NO_MODEL)
        pipeline.build_segments(path, [], str(proj), model=None, log=lambda *a: None)
    assert json.loads((proj / "cache" / "retold.json").read_text()) == saved and listed
    assert _left_out(proj, assets) == listed


def test_an_older_project_with_changed_takes_lists_only_what_it_can_place():
    late = replace(_assets()[1], id="3", sha256="3" * 64)
    for change, takes, listed in (("added", lambda a: [*a, late], True), ("reordered", lambda a: a[::-1], True),
                                  ("removed", lambda a: a[1:], False)):
        proj, assets = _told(SIX)
        _sort(proj, [0, 1, 3, 4], assets=assets)
        saved = _forget_notes(proj)
        asr_cache_path(proj / "cache", late.sha256).write_text(json.dumps(
            {"segments": [{"words": [{"word": " Extra.", "start": 0.0, "end": 0.4, "probability": 0.9}]}]}))
        _cut(proj, str(proj / "script.retold.md"), takes(assets))
        notes = json.loads((proj / "cache" / "retold.json").read_text()).get("notes")
        assert notes == (saved["notes"] if listed else None), change


def test_a_renumbered_take_keeps_its_items_and_a_replaced_take_loses_them():
    proj, assets = _told(SIX)
    _sort(proj, [0, 1, 3, 4], assets=assets)
    new = replace(assets[1], sha256="9" * 64)
    asr_cache_path(proj / "cache", new.sha256).write_text(json.dumps({"segments": [{"words": [
        {"word": t.text, "start": t.start, "end": t.end, "probability": 0.9} for t in said(SIX[4][2], 0.0)]}]}))
    first = ("Wait where is my coffee.", "take 1 · 6.5–8.0s", [2])
    renumbered = [assets[0], new, replace(assets[1], id="3")]
    assert _left_out(proj, renumbered) == [first, ("Subscribe for the next build.", "take 3 · 5.0–6.5s", [5])]
    before, after = ([i["key"] for i in _review(proj, takes) if i["kind"] == "left-out"] for takes in (assets, renumbered))
    assert after == before, "a tick stayed with the file name"
    assert _left_out(proj, [assets[0], new]) == [first]


def test_a_lost_cache_folder_gets_its_notes_back():
    proj, assets = _told(SIX)
    path = _sort(proj, [0, 1, 3, 4], assets=assets)
    listed = _left_out(proj, assets)
    (proj / "cache" / "retold.json").unlink()
    assert _left_out(proj, assets) == listed
    path.write_text(path.read_text().replace("small robot", "tiny robot"))
    assert _left_out(proj, assets) == []


def test_a_hand_edited_retold_file_lists_nothing_left_out():
    for old, new in (("small robot", "tiny robot"), ("# Hook", "# Opening")):
        for forget in (False, True):
            proj, assets = _told(SIX)
            path = _sort(proj, [0, 1, 3, 4], assets=assets)
            if forget:
                _forget_notes(proj)
            path.write_text(path.read_text().replace(old, new))
            assert _left_out(proj, assets) == [], (new, forget)


def test_the_notes_change_neither_the_sentences_nor_the_cut():
    assets, spoken = fixture_spoken()
    repeats = []
    without, listed = _derive(spoken, assets), _derive(spoken, assets, repeats)
    assert listed == without and repeats
    keep = [n for n in range(len(without[0])) if n % 3]
    real, runs = pipeline.left_out_notes, []
    for notes in (lambda *a: None, real):
        pipeline.left_out_notes = notes
        try:
            proj = _project()
            with _Fakes([[{"heading": 0, "keep": keep}]]) as fakes:
                path = Path(retell(proj, GUIDE))
            _, segments, _, _, _ = _cut(proj, str(path), _assets())
        finally:
            pipeline.left_out_notes = real
        runs.append((fakes.prompt, path.read_bytes(), [asdict(s) for s in segments]))
        saved = json.loads((proj / "cache" / "retold.json").read_text())["notes"]
        assert bool(saved) == (notes is real)
    assert runs[0] == runs[1]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
