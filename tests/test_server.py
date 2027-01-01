"""Drive `graycut serve` as a real subprocess over stdio (PLAN Phase 4 / D8).

Covers the JSON-RPC contract end to end: handshake, an align run on the cmux
fixture off the warm ASR cache, a lossless timeline fetch, an export, and a
real cancellation. The align/timeline/export tests need the fixture media + a
warm cache (this machine); cancel needs only the media. All skip cleanly on a
bare checkout.

    uv run python tests/test_server.py
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
MANIFEST = REPO / "fixtures" / "cmux" / "manifest.json"
WARM = REPO / ".graycut-run"                 # warm ASR cache from `graycut align`
CANCELLED = -32004
WARM_SOURCE = WARM
PROJECTS = []


def _inputs():
    m = json.loads(MANIFEST.read_text())
    media = Path(m["media_dir"])
    paths = [str(media / f"{i}.mp4") for i in range(1, m["take_count"] + 1)]
    return m["script_path"], paths


def _warm_ready() -> bool:
    global WARM
    if not MANIFEST.exists():
        return False
    script, paths = _inputs()
    if not ((WARM_SOURCE / "cache" / "asr").exists() and Path(script).exists()
            and all(Path(p).exists() for p in paths)):
        return False
    directory = tempfile.TemporaryDirectory(prefix="graycut-server-")
    PROJECTS.append(directory)
    WARM = Path(directory.name)
    (WARM / "cache").symlink_to(WARM_SOURCE / "cache", target_is_directory=True)
    return True


def _media_ready() -> bool:
    if not MANIFEST.exists():
        return False
    script, paths = _inputs()
    return Path(script).exists() and Path(paths[0]).exists()


class Client:
    """Minimal JSON-RPC/stdio client. A reader thread drains stdout into a queue
    so recv() can time out instead of deadlocking on a hung server."""

    def __init__(self):
        self.p = subprocess.Popen(
            ["uv", "run", "graycut", "serve"], cwd=str(REPO),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1)
        self.q: queue.Queue = queue.Queue()
        self.err: list[str] = []
        threading.Thread(target=self._drain, args=(self.p.stdout, self.q), daemon=True).start()
        threading.Thread(target=self._drain, args=(self.p.stderr, self.err), daemon=True).start()

    @staticmethod
    def _drain(stream, sink):
        for line in stream:
            line = line.rstrip("\n")
            if line:
                (sink.put if hasattr(sink, "put") else sink.append)(line)

    def send(self, method, params=None, id=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if id is not None:
            msg["id"] = id
        if params is not None:
            msg["params"] = params
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()

    def recv(self, timeout=30):
        try:
            return json.loads(self.q.get(timeout=timeout))
        except queue.Empty:
            raise TimeoutError(f"no message in {timeout}s; stderr:\n" + "\n".join(self.err[-20:]))

    def wait_id(self, id, timeout=120, notes=None):
        """Return the response with matching id, routing notifications to `notes`."""
        while True:
            m = self.recv(timeout)
            if m.get("id") == id:
                return m
            if notes is not None and "method" in m:
                notes.append(m)

    def wait_notify(self, method, timeout=30):
        while True:
            m = self.recv(timeout)
            if m.get("method") == method:
                return m

    def close(self):
        try:
            self.p.stdin.close()
        except Exception:
            pass
        try:
            self.p.wait(timeout=10)
        except Exception:
            self.p.kill()


def test_handshake():
    c = Client()
    try:
        c.send("initialize", id=1)
        r = c.wait_id(1, timeout=30)
        info = r["result"]["serverInfo"]
        assert info["name"] == "graycut", r
        methods = r["result"]["capabilities"]["methods"]
        for m in ("project.open", "align", "cancel", "timeline.get", "export", "render"):
            assert m in methods, methods
    finally:
        c.close()


def test_mutators_rejected_while_worker_busy():
    """Sync mutators share session state with the align/render worker thread; the
    server must refuse them (BUSY) while one is live. Reads stay allowed."""
    from graycut.server import BUSY, Server
    out = io.StringIO()
    s = Server(out)
    s._busy = True
    s._dispatch({"jsonrpc": "2.0", "id": 7, "method": "edits.apply", "params": {"op": {}}})
    msg = json.loads(out.getvalue().strip().splitlines()[-1])
    assert msg["error"]["code"] == BUSY, msg
    s._dispatch({"jsonrpc": "2.0", "id": 8, "method": "timeline.get", "params": {}})
    msg = json.loads(out.getvalue().strip().splitlines()[-1])
    assert msg["error"]["code"] != BUSY, msg          # read passes the gate (fails NO_TIMELINE)


def test_empty_script_opens_script_free():
    """script:"" used to pass validation and blow up mid-align on Path("").read_text()."""
    from graycut.server import Server
    srv = Server(io.StringIO())
    with tempfile.TemporaryDirectory() as tmp:
        take = Path(tmp) / "a.mp4"
        take.write_bytes(b"stand-in")
        res = srv.m_project_open({"project": str(Path(tmp) / "proj"), "inputs": [str(take)],
                                  "script": ""})
    assert res["takes"] == 1, res
    assert srv._session.script is None, srv._session.script


def test_busy_clears_before_the_worker_answers():
    """A client that fires its next request the instant it reads an async reply
    must not be refused."""
    from graycut.server import Server
    busy_at_write = []

    class Watch(io.StringIO):
        def write(self, data):
            busy_at_write.append(srv._busy)
            return super().write(data)

    srv = Server(Watch())
    srv._methods["slow.op"] = (lambda p: {"ok": True}, True)
    srv._dispatch({"jsonrpc": "2.0", "id": 1, "method": "slow.op"})
    srv._worker.join(timeout=10)
    assert busy_at_write == [False], busy_at_write


def test_malformed_frames_do_not_kill_the_loop():
    c = Client()
    try:
        for bad in ("5", "[]", '[{"jsonrpc": "2.0", "method": "initialize", "id": 9}]'):
            c.p.stdin.write(bad + "\n")
            c.p.stdin.flush()
            r = c.recv(timeout=10)
            assert r.get("error", {}).get("code") == -32600, r
        for method in ([], {}, None, True, 5, 1.5):
            c.send(method, id=7)
            r = c.recv(timeout=10)
            assert r["id"] == 7, r
            assert r.get("error", {}).get("code") == -32600, r
        c.p.stdin.write('{"jsonrpc":"2.0","id":8}\n')
        c.p.stdin.flush()
        r = c.recv(timeout=10)
        assert r["id"] == 8, r
        assert r.get("error", {}).get("code") == -32600, r
        c.send("unknown.method", id=9)
        r = c.recv(timeout=10)
        assert r["id"] == 9, r
        assert r.get("error", {}).get("code") == -32601, r
        c.send("initialize", id=1)
        r = c.wait_id(1, timeout=30)
        assert r["result"]["serverInfo"]["name"] == "graycut", r
    finally:
        c.close()


def test_align_timeline_export():
    if not _warm_ready():
        print("SKIP: cmux fixture media / warm ASR cache not present")
        return
    script, paths = _inputs()
    c = Client()
    try:
        c.send("project.open", {"project": str(WARM), "script": script, "inputs": paths}, id=1)
        assert "result" in c.wait_id(1, timeout=30), "project.open failed"

        notes: list = []
        c.send("align", id=2)
        r = c.wait_id(2, timeout=300, notes=notes)
        assert "result" in r, r
        summ = r["result"]
        assert summ["segments"] > 0 and summ["spans_covered"] > 0, summ
        assert sum(1 for n in notes if n.get("method") == "progress") >= 2, "expected progress stream"

        c.send("timeline.get", id=3)
        tl = c.wait_id(3, timeout=30)["result"]
        assert tl["timebase"] == 30, tl["timebase"]
        segs = tl["segments"]
        assert len(segs) == summ["segments"], (len(segs), summ["segments"])
        # lossless rational time on the wire (D12) — integer num/den, no float seconds
        raw = json.dumps(tl)
        assert "source_in_s" not in raw and "source_out_s" not in raw, "float seconds leaked to the wire"
        cursor = -1
        for s in segs:
            for k in ("source_in", "source_out", "timeline_start", "duration"):
                assert s[k]["den"] == 30 and isinstance(s[k]["num"], int), (k, s[k])
            assert s["duration"]["num"] >= 1, s
            assert s["timeline_start"]["num"] >= cursor, "timeline not monotonic"
            cursor = s["timeline_start"]["num"]
            assert 0.0 <= s["confidence"] <= 1.0, s
        assert tl["assets"], "no assets in timeline"
        for a in tl["assets"].values():
            assert Path(a["path"]).exists(), a["path"]

        # script.get: the full span set (incl. uncovered), for the shell's script panel
        c.send("script.get", id=5)
        sg = c.wait_id(5, timeout=30)["result"]
        assert sg["source"] == "file" and "auto" not in sg, sg
        spans = sg["spans"]
        assert len(spans) == summ["sentences"], (len(spans), summ["sentences"])
        assert [s["span_id"] for s in spans] == list(range(len(spans))), "span_ids not 0..n-1"
        assert all(s["text"] for s in spans), "a span has empty text"
        assert all(isinstance(s["is_numeral"], bool) for s in spans), "is_numeral not bool"
        covered = {s["span_id"] for s in segs}
        assert covered <= {s["span_id"] for s in spans}, "timeline span not in script"

        c.send("words.get", id=6)
        words = c.wait_id(6, timeout=30)["result"]["words"]
        assert words, "no corrected words for a covered timeline"
        span_text = {s["span_id"]: s["text"] for s in spans}
        for w in words:
            assert w["start_ms"] < w["end_ms"], w
            assert w["text"].strip() == w["text"] and w["text"], w
            assert w["span_id"] in span_text, w
            assert span_text[w["span_id"]][w["char_lo"]:w["char_hi"]] == w["text"], w
        for a, b in zip(words, words[1:]):
            assert a["end_ms"] <= b["start_ms"], (a, b)
        probe = (words[0]["start_ms"] + words[0]["end_ms"]) // 2
        assert len([w for w in words if w["start_ms"] <= probe < w["end_ms"]]) == 1

        with tempfile.TemporaryDirectory() as d:
            xml, otio = os.path.join(d, "t.xml"), os.path.join(d, "t.otio")
            srt = os.path.join(d, "t.words.srt")
            subtitles, text, word_text = [str(Path(d) / name) for name in
                                          ("subtitles.srt", "subtitles.txt", "words.txt")]
            c.send("export", {"out_xml": xml, "out_otio": otio, "out_srt": srt,
                              "out_transcript_srt": subtitles, "out_transcript_txt": text,
                              "out_words_txt": word_text}, id=4)
            assert "result" in c.wait_id(4, timeout=30)
            assert "<clipitem" in Path(xml).read_text() and Path(otio).exists()

            cues = [b.splitlines() for b in Path(srt).read_text(encoding="utf-8").split("\n\n")
                    if b.strip()]
            assert len(cues) == len(words), (len(cues), len(words))
            assert [c_[2] for c_ in cues] == [w["text"] for w in words]
            sentences = [b.splitlines() for b in Path(subtitles).read_text().split("\n\n") if b.strip()]
            assert Path(text).read_text().splitlines() == [f"[{c[1]}] {c[2]}" for c in sentences]
            assert Path(word_text).read_text().splitlines() == [f"[{c[1]}] {c[2]}" for c in cues]
    finally:
        c.close()


def test_waveform_rpc():
    """waveform.get returns a 20/s normalized envelope for a take, plus its VAD
    speech regions (for the 'voice here' tint). Needs the warm cache's 16k WAVs."""
    if not _warm_ready():
        print("SKIP: cmux fixture media / warm ASR cache not present")
        return
    script, paths = _inputs()
    c = Client()
    try:
        c.send("project.open", {"project": str(WARM), "script": script, "inputs": paths}, id=1)
        assert "result" in c.wait_id(1, timeout=30)
        c.send("align", id=2)
        assert "result" in c.wait_id(2, timeout=300, notes=[])

        c.send("timeline.get", id=3)
        aid = c.wait_id(3, timeout=30)["result"]["segments"][0]["asset_id"]

        c.send("waveform.get", {"asset_id": aid}, id=4)
        wf = c.wait_id(4, timeout=30)["result"]
        assert wf["rate"] == 20, wf["rate"]
        peaks = wf["peaks"]
        assert peaks and all(0.0 <= p <= 1.0 for p in peaks), "peaks must be a non-empty 0..1 envelope"
        assert max(peaks) == 1.0, "normalized to the file's global peak"
        assert isinstance(wf["regions"], list), "VAD regions ride along for the tint"

        # an unknown take is a clean INVALID_PARAMS, not a crash
        c.send("waveform.get", {"asset_id": "nope"}, id=5)
        assert c.wait_id(5, timeout=30)["error"]["code"] == -32602
    finally:
        c.close()


def _seq_dur(xml_path) -> int:
    import xml.etree.ElementTree as ET
    return int(ET.parse(xml_path).getroot().findtext(".//sequence/duration"))


def test_edits_rpc():
    """Apply a real edit over RPC, prove the post-edit timeline flows to export,
    that an impossible op is rejected, and that remove (undo) restores geometry."""
    if not _warm_ready():
        print("SKIP: cmux fixture media / warm ASR cache not present")
        return
    script, paths = _inputs()
    edits_json = WARM / "edits.json"
    existed = edits_json.exists()
    c = Client()
    try:
        c.send("project.open", {"project": str(WARM), "script": script, "inputs": paths}, id=1)
        assert "result" in c.wait_id(1, timeout=30)
        c.send("align", id=2)
        assert "result" in c.wait_id(2, timeout=300, notes=[])

        c.send("timeline.get", id=3)
        tl0 = c.wait_id(3, timeout=30)["result"]
        seg = tl0["segments"][0]
        dur0 = seg["duration"]["num"]
        c.send("words.get", id=30)
        words0 = c.wait_id(30, timeout=30)["result"]["words"]

        # apply: extend the first clip's out by 500ms
        c.send("edits.apply", {"op": {"kind": "adjust", "seg_id": seg["seg_id"],
                                      "edge": "out", "delta_ms": 500}}, id=4)
        res = c.wait_id(4, timeout=30)
        assert "result" in res, res
        applied = res["result"]["log"][-1]
        assert applied["status"] in ("applied", "clamped"), applied
        new_dur = res["result"]["timeline"]["segments"][0]["duration"]["num"]
        assert new_dur > dur0, (dur0, new_dur)          # incremental rebuild reflects the edit

        edited_words = res["result"]["words"]
        assert edited_words and edited_words != words0, "words did not follow the edit"

        c.send("edits.list", id=5)
        assert len(c.wait_id(5, timeout=30)["result"]["log"]) == 1

        # reject: an impossible op never enters the log
        c.send("edits.apply", {"op": {"kind": "mark", "span_id": seg["span_id"],
                                      "mark": "obliterate"}}, id=6)
        assert c.wait_id(6, timeout=30)["error"]["code"] == -32005
        c.send("edits.list", id=7)
        assert len(c.wait_id(7, timeout=30)["result"]["log"]) == 1, "rejected op must not persist"

        # export flows through the post-edit timeline
        with tempfile.TemporaryDirectory() as d:
            xml = os.path.join(d, "t.xml")
            c.send("export", {"out_xml": xml}, id=8)
            assert "result" in c.wait_id(8, timeout=30)
            edited_seq = _seq_dur(xml)

        # remove (undo) restores the original geometry
        c.send("edits.undo", id=9)
        back = c.wait_id(9, timeout=30)["result"]
        assert back["timeline"]["segments"][0]["duration"]["num"] == dur0, "undo did not restore"
        assert not back["log"], "log empty after undo"
        assert back["words"] == words0, "undo did not restore the word stream"

        with tempfile.TemporaryDirectory() as d:
            xml = os.path.join(d, "t.xml")
            c.send("export", {"out_xml": xml}, id=10)
            assert "result" in c.wait_id(10, timeout=30)
            assert _seq_dur(xml) < edited_seq, "undo must shrink the exported sequence back"
    finally:
        c.close()
        if not existed and edits_json.exists():         # leave the warm bundle as we found it
            edits_json.unlink()
            (WARM / "edits.required").unlink(missing_ok=True)


def test_derived_notes_never_reach_a_scripted_review():
    """A project that once ran script-free keeps its notes on disk; a run with an
    explicit --script must not replay them into the review queue."""
    if not _warm_ready():
        print("SKIP: cmux fixture media / warm ASR cache not present")
        return
    script, paths = _inputs()
    auto_md, prov = WARM / "script.auto.md", WARM / "cache" / "autoscript.json"
    assert not auto_md.exists(), "warm bundle is scripted; a stale script.auto.md would skew this"
    reviewed_json = WARM / "reviewed.json"
    c = Client()
    try:
        c.send("project.open", {"project": str(WARM), "script": script, "inputs": paths}, id=1)
        assert "result" in c.wait_id(1, timeout=30)
        c.send("align", id=2)
        assert "result" in c.wait_id(2, timeout=300, notes=[])

        c.send("review.get", id=3)
        before = c.wait_id(3, timeout=30)["result"]
        assert not any(i["kind"] == "ambiguous-repeat" for i in before["items"]), \
            "a scripted project must gain no derived-note items"

        c.send("timeline.get", id=4)
        seg = c.wait_id(4, timeout=30)["result"]["segments"][0]
        den = seg["source_in"]["den"]
        auto_md.write_text("planted by test_derived_notes_never_reach_a_scripted_review\n")
        prov.write_text(json.dumps({
            "markdown_sha": hashlib.sha256(auto_md.read_bytes()).hexdigest(),
            "notes": [
                {"kind": "ambiguous_repeat", "asset_id": seg["asset_id"],
                 "start": seg["source_in"]["num"] / den,
                 "end": seg["source_out"]["num"] / den,
                 "reason": "similar (66.7) to a later read but below the 75 threshold"}]}))

        c.send("review.get", id=5)
        after = c.wait_id(5, timeout=30)["result"]
        assert not any(i["kind"] == "ambiguous-repeat" for i in after["items"]), \
            "a stale derived note leaked into a scripted review queue"
        assert after["counts"]["total"] == before["counts"]["total"]
    finally:
        c.close()
        for f in (auto_md, prov, reviewed_json):
            if f.exists():
                f.unlink()


def test_review_and_lexicon_rpc():
    """Phase 7 over the wire: review.get aggregates human-eyes items, review.mark
    persists to reviewed.json, and lexicon.get/save round-trip (a saved edit is
    read back — it feeds the reconciler, so no ASR is invalidated)."""
    if not _warm_ready():
        print("SKIP: cmux fixture media / warm ASR cache not present")
        return
    script, paths = _inputs()
    reviewed_json, lexicon_json = WARM / "reviewed.json", WARM / "lexicon.json"
    lex_backup = lexicon_json.read_text() if lexicon_json.exists() else None
    c = Client()
    try:
        c.send("project.open", {"project": str(WARM), "script": script, "inputs": paths}, id=1)
        assert "result" in c.wait_id(1, timeout=30)
        c.send("align", id=2)
        assert "result" in c.wait_id(2, timeout=300, notes=[])

        # review.get: real cmux has flagged segments (ad-lib/low-conf/alternates)
        c.send("review.get", id=3)
        rev = c.wait_id(3, timeout=30)["result"]
        assert isinstance(rev["items"], list) and rev["items"], "expected review items on cmux"
        for it in rev["items"]:
            assert it["key"] and it["kind"] and "reviewed" in it, it
        total0 = rev["counts"]["total"]

        # review.mark: mark one reviewed -> persists -> re-get shows it reviewed, count drops
        key = rev["items"][0]["key"]
        c.send("review.mark", {"key": key, "reviewed": True}, id=4)
        assert c.wait_id(4, timeout=30)["result"]["reviewed"] is True
        assert reviewed_json.exists() and key in json.loads(reviewed_json.read_text())
        c.send("review.get", id=5)
        rev2 = c.wait_id(5, timeout=30)["result"]
        assert next(i for i in rev2["items"] if i["key"] == key)["reviewed"] is True
        assert rev2["counts"]["total"] == total0 - 1, (rev2["counts"]["total"], total0)

        # lexicon.get / save round-trip
        c.send("lexicon.get", id=6)
        lex = c.wait_id(6, timeout=30)["result"]["lexicon"]
        assert isinstance(lex, dict)
        lex2 = {**lex, "graycuttest": ["gray cut test"]}
        c.send("lexicon.save", {"lexicon": lex2}, id=7)
        saved = c.wait_id(7, timeout=30)["result"]
        assert saved["reprocess_required"] is True and saved["terms"] == len(lex2)
        c.send("lexicon.get", id=8)
        assert c.wait_id(8, timeout=30)["result"]["lexicon"].get("graycuttest") == ["gray cut test"]
    finally:
        c.close()
        if reviewed_json.exists():
            reviewed_json.unlink()
        if lex_backup is not None:               # restore the warm bundle's lexicon
            lexicon_json.write_text(lex_backup)
        elif lexicon_json.exists():
            lexicon_json.unlink()


def test_qa_rpc_errors():
    """qa.run is registered async and validates its inputs: no timeline -> NO_TIMELINE,
    bogus mp4 -> INVALID_PARAMS. (A real QA run needs minutes of ASR — covered by the
    CLI acceptance run, not the suite.)"""
    c = Client()
    try:
        c.send("initialize", id=1)
        methods = c.wait_id(1, timeout=30)["result"]["capabilities"]["methods"]
        assert "qa.run" in methods, methods
    finally:
        c.close()
    if not _warm_ready():
        print("SKIP: cmux fixture media / warm ASR cache not present")
        return
    script, paths = _inputs()
    c = Client()
    try:
        c.send("project.open", {"project": str(WARM), "script": script, "inputs": paths}, id=1)
        assert "result" in c.wait_id(1, timeout=30)
        c.send("qa.run", {"mp4": "/nope/cut.mp4"}, id=2)
        assert c.wait_id(2, timeout=30)["error"]["code"] == -32002   # no timeline yet
        c.send("align", id=3)
        assert "result" in c.wait_id(3, timeout=300, notes=[])
        c.send("qa.run", {"mp4": "/nope/cut.mp4"}, id=4)
        assert c.wait_id(4, timeout=30)["error"]["code"] == -32602   # mp4 not found
    finally:
        c.close()


def test_cancel():
    if not _media_ready():
        print("SKIP: cmux fixture media not present")
        return
    script, paths = _inputs()
    with tempfile.TemporaryDirectory() as proj:      # cold cache -> a real ~1s ingest window to cancel in
        c = Client()
        try:
            c.send("project.open", {"project": proj, "script": script, "inputs": [paths[0]]}, id=1)
            assert "result" in c.wait_id(1, timeout=30)
            c.send("align", id=2)
            c.wait_notify("progress", timeout=60)     # ingest started; we're mid-run
            c.send("cancel", id=3)
            ack = c.wait_id(3, timeout=30)
            assert ack["result"]["cancelled"] is True, ack
            done = c.wait_id(2, timeout=60)           # align must end cancelled, not succeed
            assert "error" in done and done["error"]["code"] == CANCELLED, done
        finally:
            c.close()


def test_initialize_reports_model_and_tools():
    c = Client()
    try:
        c.send("initialize", id=1)
        r = c.wait_id(1, timeout=30)["result"]
        m = r["model"]
        assert set(m) == {"repo", "present", "path", "size_bytes"}, m
        assert m["repo"].startswith("mlx-community/"), m
        t = r["tools"]
        assert set(t) == {"ffmpeg", "ffprobe", "brew"}, t   # values: absolute path or None
        assert "model.download" in r["capabilities"]["methods"]
    finally:
        c.close()


def test_model_download_cached_offline():
    """model.download resolves from a fake offline HF cache — proves the RPC is
    registered, dispatches async, and returns {path} without touching the network.
    Client()'s Popen inherits os.environ, so env is staged before spawn and the
    PREVIOUS values are restored after (never plain-deleted)."""
    saved = {k: os.environ.get(k) for k in ("HF_HOME", "HF_HUB_OFFLINE")}
    try:
        with tempfile.TemporaryDirectory() as td:
            os.environ["HF_HOME"] = td
            os.environ["HF_HUB_OFFLINE"] = "1"
            # minimal HF cache layout (same shape as tests/test_model_status.py)
            repo = "mlx-community/whisper-large-v3-turbo"
            flat = "models--" + repo.replace("/", "--")
            rev = "0" * 40
            snap = Path(td) / "hub" / flat / "snapshots" / rev
            snap.mkdir(parents=True)
            (Path(td) / "hub" / flat / "refs").mkdir(parents=True)
            (Path(td) / "hub" / flat / "refs" / "main").write_text(rev)
            (snap / "config.json").write_text("{}")
            # weights REQUIRED: download_model verifies config+weights usability
            # (asr._snapshot_usable) and raises on a config-only snapshot
            (snap / "weights.safetensors").write_bytes(b"\0" * 4096)
            c = Client()
            try:
                c.send("model.download", id=1)
                r = c.wait_id(1, timeout=60, notes=[])
                assert Path(r["result"]["path"]).is_dir(), r
            finally:
                c.close()
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def test_project_open_no_script():
    """script is optional now: the guard must complain about inputs, never the
    absent script, and a bad script path must still be refused."""
    c = Client()
    try:
        with tempfile.TemporaryDirectory() as proj:
            c.send("project.open", {"project": proj}, id=1)
            e = c.wait_id(1, timeout=30)["error"]
            assert e["code"] == -32602 and "script" not in e["message"], e

            c.send("project.open", {"project": proj, "inputs": ["/nope/take.mp4"]}, id=2)
            e = c.wait_id(2, timeout=30)["error"]
            assert (e["code"], e["message"]) == (
                -32602, "1 take was not found. Is the drive connected?\n/nope/take.mp4"), e

            c.send("project.open", {"project": proj, "inputs": ["/nope/1.mp4", "/nope/2.mp4"]}, id=4)
            e = c.wait_id(4, timeout=30)["error"]
            assert (e["code"], e["message"]) == (
                -32602, "2 takes were not found. Is the drive connected?\n/nope/1.mp4\n/nope/2.mp4"), e

            c.send("project.open", {"project": proj, "script": "/nope/s.md",
                                    "inputs": ["/nope/take.mp4"]}, id=3)
            e = c.wait_id(3, timeout=30)["error"]
            assert e["code"] == -32602 and "script not found" in e["message"], e
    finally:
        c.close()


@contextmanager
def _retell_project():
    from dataclasses import replace
    from unittest.mock import patch

    from graycut import pipeline
    from graycut.server import Server
    from test_scriptless_e2e import _assets, _project

    proj = _project(("local", "elevenlabs"))
    guide, retold, sorts = proj / "script.md", proj / "script.retold.md", []
    guide.write_text("# Hook\nA written hook nobody said.\n\n## Middle\nWritten middle.\n\n## End\nWritten end.\n")
    takes = Path(tempfile.mkdtemp(prefix="retell-takes-"))
    assets = [replace(a, path=str(takes / a.filename)) for a in _assets()]
    for a in assets:
        Path(a.path).write_bytes(b"stand-in take")
    server = Server(io.StringIO())

    def in_this_process(prepare, args, engine, log, cancel):
        if prepare is pipeline.retell_script:
            sorts.append(args)
        try:
            return prepare(*args, log=log, cancel=cancel)
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc

    def build(keep=None, **changes):
        def place(name, prompt, tools, call, **options):
            assert keep, "the AI was called"
            call("place", {"sections": [{"heading": 0, "keep": keep}]})
        with patch.object(pipeline, "run_provider", place):
            server.m_project_open({"project": str(proj), "script": str(guide), "inputs": [a.path for a in assets],
                                   "retell": {"provider": "claude", "model": "fake-model"}, **changes})
            return server._align()

    with patch("graycut.source._prepare_in_process", in_this_process), \
            patch.object(pipeline, "ingest", lambda inputs, cache, cancel=None: list(assets)):
        yield SimpleNamespace(proj=proj, guide=guide, retold=retold, assets=assets, server=server, sorts=sorts,
                              build=build, files=lambda: (retold.read_bytes(),
                                                          (proj / "cache" / "retold.json").read_bytes()))


def test_project_open_with_retell_cuts_against_the_retold_file():
    from unittest.mock import patch

    from graycut import pipeline
    from graycut.autoscript import _derive, retold_ids
    from graycut.script_norm import normalize_script
    from graycut.server import INVALID_PARAMS, RpcError

    def keep_all_but_the_first(name, prompt, tools, call, **options):
        call("place", {"sections": [{"heading": 0, "keep": list(range(1, n // 2))},
                                    {"heading": 2, "keep": list(range(n // 2, n))}]})
        return {}

    def shown(server):
        return [span["text"] for span in server.m_script_get({})["spans"]]

    with _retell_project() as p:
        proj, guide, retold, assets, server = p.proj, p.guide, p.retold, p.assets, p.server
        spoken = {a.id: pipeline.transcribe(a.id, "", a.sha256, "", proj / "cache")[0] for a in assets}
        sentences = _derive(spoken, assets)[0]
        dropped, n = sentences[0], len(sentences)
        opened = {"project": str(proj), "script": str(guide), "inputs": [a.path for a in assets]}

        with patch.object(pipeline, "run_provider", side_effect=AssertionError("the AI was called")):
            server.m_project_open({**opened, "retell": {"provider": "claude", "model": ""}})
            try:
                server._align()
                raise AssertionError("a retell cut without a model was accepted")
            except RpcError as exc:
                assert exc.code == INVALID_PARAMS and exc.message.startswith("Choose an AI model"), exc.message
            assert not retold.exists()

        with patch.object(pipeline, "run_provider", keep_all_but_the_first):
            server.m_project_open({**opened, "retell": {"provider": "claude", "model": "fake-model"}})
            summary = server._align()
        said = [span.text for span in normalize_script(retold.read_text())[0]]
        assert retold_ids(retold.read_text()) == list(range(1, n))
        assert shown(server) == said and "A written hook nobody said." not in said, shown(server)[:3]
        assert summary["sentences"] == len(said) and summary["spans_covered"] > len(said) // 2, summary
        assert {s["title"]: s["id"] for s in server.m_broll_sections({})["sections"]} == \
            {"Hook": "section:0", "End": "section:0/2"}
        middle = (dropped[0].start + dropped[-1].end) / 2
        assert not any(s.asset_id == dropped[0].asset_id and s.source_in_s <= middle < s.source_out_s
                       for s in server._last.segments), "the dropped telling is still in the cut"
        assert guide.read_text().startswith("# Hook\nA written hook nobody said."), "the written script changed"

        with patch.object(pipeline, "run_provider", side_effect=AssertionError("the AI was called again")):
            server.m_project_open({**opened, "retell": {"provider": "claude", "model": ""}})
            assert server._session.script == str(retold)
            server._align()
            assert shown(server) == said

        with patch.object(pipeline, "run_provider", side_effect=AssertionError("the AI was called again")):
            server.m_project_open(opened)
            assert server._session.script == str(guide), "a project without the mark read the retold file"


def test_retold_takes_changed_before_the_first_cut_are_sorted_again():
    from unittest.mock import patch

    from graycut.autoscript import retold_ids

    with _retell_project() as p:
        with patch("graycut.server.build_segments", side_effect=RuntimeError("stopped")):
            try:
                p.build([1, 2, 3])
                raise AssertionError("the first build was not stopped")
            except RuntimeError as exc:
                assert str(exc) == "stopped", exc
        before = p.files()
        p.assets.reverse()
        p.build([2, 3, 4])
        assert retold_ids(p.retold.read_text()) == [2, 3, 4], "changed takes were cut against the old sorting"
        assert all(new != old for new, old in zip(p.files(), before))


def test_a_finished_cut_keeps_its_retold_script():
    from graycut.asr import asr_cache_path

    for change in ("takes", "dictionary", "engine"):
        with _retell_project() as p:
            p.build(list(range(1, 40)))
            before, cache, changes = p.files(), p.proj / "cache", {}
            if change == "takes":
                p.assets.reverse()
            elif change == "dictionary":
                changes["vocabulary"] = "Caveman"
                for a in p.assets:
                    shutil.copy(asr_cache_path(cache, a.sha256), asr_cache_path(cache, a.sha256, vocab=["Caveman"]))
            else:
                p.server._engine = "elevenlabs"
            p.sorts.clear()
            assert p.build(**changes)["segments"] > 0, change
            assert not p.sorts, f"{change}: the takes were sorted again"
            assert p.files() == before, f"{change}: the retold script was written again"


def test_an_edit_stays_on_its_sentence_when_retold_takes_are_reordered():
    with _retell_project() as p:
        p.build(list(range(1, 40)))
        before, said = p.files(), p.server._last.st.spans[3].text
        p.server.m_edits_apply({"kind": "mark", "span_id": 3, "mark": "needs-review"})
        p.sorts.clear()
        p.assets.append(p.assets.pop(-2))
        p.build()
        assert not p.sorts and p.files() == before, "the script was sorted again under an edit"
        assert [e["status"] for e in p.server._last.edit_log] == ["applied"]
        marked = [s.span_id for s in p.server._last.segments if "needs-review" in s.markers]
        assert marked and {p.server._last.st.spans[i].text for i in marked} == {said}, (marked, said)


def test_an_edit_keeps_the_retold_script_after_every_take_was_removed():
    with _retell_project() as p:
        p.build(list(range(1, 40)))
        before = p.files()
        p.server.m_edits_apply({"kind": "mark", "span_id": 3, "mark": "needs-review"})
        p.build(inputs=[])
        assert json.loads((p.proj / "timeline.json").read_text())["segments"] == []
        p.sorts.clear()
        p.assets.reverse()
        p.build()
        assert not p.sorts and p.files() == before, "the script was sorted again under an edit"


def test_a_deleted_retold_script_is_sorted_again_after_the_first_cut():
    from graycut.autoscript import retold_ids

    with _retell_project() as p:
        p.build([1, 2, 3])
        p.retold.unlink()
        p.build([2, 3, 4])
        assert retold_ids(p.retold.read_text()) == [2, 3, 4]


def _left_out(server):
    return [i for i in server.m_review_get({})["items"] if i["kind"] == "left-out"]


def test_review_lists_what_retell_left_out():
    with _retell_project() as p:
        p.build([0, 1, 2, 5, *range(6, 40)])
        items = _left_out(p.server)
        neighbours = next(i for i in items if 3 in i["ids"])
        assert neighbours["ids"] == [3, 4] and neighbours["detail"].startswith("take "), neighbours
        assert any(not i["ids"] for i in items), "the close repeats the AI never saw are missing"
        assert p.server.m_review_get({})["counts"]["left-out"] == len(items)

        p.server.m_review_mark({"key": neighbours["key"]})
        p.build()
        assert _left_out(p.server) == [{**i, "reviewed": i["key"] == neighbours["key"]} for i in items]
        assert p.server.m_review_get({})["counts"]["left-out"] == len(items) - 1

        copy = p.server.m_sequences_duplicate({"id": p.server._sequence()})["sequence"]["id"]
        p.server.m_sequences_open({"id": copy})
        assert not _left_out(p.server), "a second sequence lists what the first cut left out"


def test_an_older_retold_cut_lists_what_was_left_out_on_the_next_build():
    with _retell_project() as p:
        p.build([0, 1, 2, 5, *range(6, 40)])
        items, path, timeline = _left_out(p.server), p.proj / "cache" / "retold.json", p.proj / "timeline.json"
        saved, cut = json.loads(path.read_text()), json.loads(timeline.read_text())["segments"]
        path.write_text(json.dumps({k: v for k, v in saved.items() if k != "notes"}))
        retold = p.retold.read_bytes()
        assert _left_out(p.server) == [] != items
        p.sorts.clear()
        p.build()
        assert _left_out(p.server) == items and json.loads(path.read_text()) == saved
        assert not p.sorts and p.retold.read_bytes() == retold, "the takes were sorted again"
        assert json.loads(timeline.read_text())["segments"] == cut, "the cut changed"


def test_only_an_unedited_retold_project_lists_what_was_left_out():
    with _retell_project() as p:
        p.build([0, 1, 2, 5, *range(6, 40)])
        assert _left_out(p.server)
        p.build(retell=None)
        assert p.server._session.script == str(p.guide) and not _left_out(p.server)
        p.build()
        assert _left_out(p.server)
        p.retold.write_text(p.retold.read_text() + "\nA line I added.\n")
        assert not _left_out(p.server)
        p.build()
        assert not _left_out(p.server)


def test_left_out_sentences_private_text_hits_and_cut_hints_are_listed_side_by_side():
    from broll_fixtures import tiny_media
    from graycut import broll_media

    with _retell_project() as p:
        clip = tiny_media(Path(p.assets[0].path).parent, audio=False, seconds=1)
        entry = broll_media.register_media([clip], "screencast", {}, 30)[0]
        broll_media.seed_media(str(p.proj), [entry])
        p.build([0, 1, 2, 5, *range(6, 40)])
        left_out, server = _left_out(p.server), p.server
        server.m_edits_apply({"op": {"kind": "timeline_edit", "action": "place", "asset_id": entry.asset.id,
                                     "track_id": "v2", "start_frame": 0, "source_in_s": 0, "source_out_s": 0.4}})
        server.m_screen_text_save({"asset_id": entry.asset.id, "source_sha256": entry.asset.sha256, "start_s": 0.0, "end_s": 1.0,
                                   "hits": [{"kind": "key", "start_s": 0.25, "end_s": 0.5,
                                             "box": {"x": 0.1, "y": 0.2, "width": 0.3, "height": 0.02}}]})

        def counts():
            found = server.m_review_get({})["counts"]
            return found["left-out"], found.get("private-text", 0), found.get("cut-report", 0)

        def warned():
            return server.m_screen_text_sources({})["warnings"]

        private = [i for i in server.m_review_get({})["items"] if i["kind"] == "private-text"]
        hints = [i for i in server.m_review_get({})["items"] if i["kind"] == "cut-report"]
        assert _left_out(server) == left_out and len(private) == 1 and hints
        assert counts() == (len(left_out), 1, len(hints)) and warned()[0].startswith("1 possible private text hit")
        server.m_review_mark({"key": left_out[0]["key"]})
        assert counts() == (len(left_out) - 1, 1, len(hints)) and warned()[0].startswith("1 possible private text hit")
        server.m_review_mark({"key": private[0]["key"]})
        assert _left_out(server) == [{**left_out[0], "reviewed": True}, *left_out[1:]] and not warned()
        assert counts() == (len(left_out) - 1, 0, len(hints))
        server.m_review_mark({"key": hints[0]["key"]})
        assert counts() == (len(left_out) - 1, 0, len(hints) - 1)


def test_scriptless_open_and_script_get_source():
    """project.open with inputs only derives a script during align, and script.get
    reports source=auto plus the engine that derived it."""
    if not _warm_ready():
        print("SKIP: cmux fixture media / warm ASR cache not present")
        return
    _, paths = _inputs()
    with tempfile.TemporaryDirectory() as proj:
        cache = Path(proj) / "cache"      # borrow the warm ASR/audio caches, write nothing back
        cache.mkdir()
        for sub in ("asr", "audio"):
            (cache / sub).symlink_to(WARM / "cache" / sub)
        c = Client()
        try:
            c.send("project.open", {"project": proj, "inputs": paths}, id=1)
            r = c.wait_id(1, timeout=30)
            assert "result" in r, r
            assert r["result"]["takes"] == len(paths), r

            c.send("align", id=2)
            summ = c.wait_id(2, timeout=600, notes=[])
            assert "result" in summ, summ
            assert summ["result"]["segments"] > 0, summ

            c.send("script.get", id=3)
            sg = c.wait_id(3, timeout=30)["result"]
            assert sg["source"] == "auto", sg
            auto = sg["auto"]
            assert auto["path"] == str(Path(proj) / "script.auto.md"), auto
            assert auto["engine"] and auto["edited"] is False, auto
            assert len(sg["spans"]) == summ["result"]["sentences"], sg["spans"]
            assert Path(auto["path"]).exists(), auto
        finally:
            c.close()


def test_derived_note_reaches_review_rpc_until_the_script_is_edited():
    """Script-free mode over the wire: a note in cache/autoscript.json surfaces as
    a seekable review.get item, and stops surfacing once the script is hand-edited."""
    if not _warm_ready():
        print("SKIP: cmux fixture media / warm ASR cache not present")
        return
    _, paths = _inputs()
    with tempfile.TemporaryDirectory() as proj:
        cache = Path(proj) / "cache"
        cache.mkdir()
        for sub in ("asr", "audio"):
            (cache / sub).symlink_to(WARM / "cache" / sub)
        c = Client()
        try:
            c.send("project.open", {"project": proj, "inputs": paths}, id=1)
            assert "result" in c.wait_id(1, timeout=30)
            c.send("align", id=2)
            assert "result" in c.wait_id(2, timeout=600, notes=[])

            prov_path = cache / "autoscript.json"
            prov = json.loads(prov_path.read_text())
            prov["notes"] = []
            prov_path.write_text(json.dumps(prov))
            c.send("review.get", id=3)
            before = c.wait_id(3, timeout=30)["result"]

            c.send("timeline.get", id=4)
            seg = c.wait_id(4, timeout=30)["result"]["segments"][0]
            den = seg["source_in"]["den"]
            prov["notes"] = [
                {"kind": "ambiguous_repeat", "asset_id": seg["asset_id"],
                 "start": seg["source_in"]["num"] / den,
                 "end": seg["source_out"]["num"] / den,
                 "reason": "similar (66.7) to a later read but below the 75 threshold"}]
            prov_path.write_text(json.dumps(prov))

            c.send("review.get", id=5)
            after = c.wait_id(5, timeout=30)["result"]
            item = next(i for i in after["items"] if i["kind"] == "ambiguous-repeat")
            assert item["key"].startswith(f"ambiguous-repeat:{seg['asset_id']}:"), item["key"]
            assert "75 threshold" in item["detail"]
            assert item["at_s"] == round(
                seg["timeline_start"]["num"] / seg["timeline_start"]["den"], 3)
            assert after["counts"]["ambiguous-repeat"] == 1
            assert after["counts"]["total"] == before["counts"]["total"] + 1

            auto_md = Path(proj) / "script.auto.md"
            auto_md.write_text(auto_md.read_text() + "\nA line the user added.\n")
            c.send("review.get", id=6)
            edited = c.wait_id(6, timeout=30)["result"]
            assert not any(i["kind"] == "ambiguous-repeat" for i in edited["items"]), \
                "notes describe a derivation the edited script no longer follows"
            assert edited["counts"]["total"] == before["counts"]["total"]
        finally:
            c.close()


def test_graycut_serve_drives_sequences_over_json_rpc():
    if not _warm_ready():
        print("SKIP: cmux fixture media / warm ASR cache not present")
        return
    script, paths = _inputs()
    trash = Path(tempfile.mkdtemp(prefix="graycut-trash-"))
    os.environ["GRAYCUT_TRASH_DIR"] = str(trash)
    try:
        c = Client()
    finally:
        del os.environ["GRAYCUT_TRASH_DIR"]
    try:
        c.send("project.open", {"project": str(WARM), "script": script, "inputs": paths}, id=1)
        assert c.wait_id(1, timeout=30)["result"]["sequence"] == "main"
        c.send("align", id=2)
        assert "result" in c.wait_id(2, timeout=300), "align failed"
        c.send("sequences.create", {"name": "Tall", "shape": "tall"}, id=3)
        tall = c.wait_id(3)["result"]["sequence"]["id"]
        c.send("sequences.open", {"id": tall}, id=4)
        assert c.wait_id(4)["result"]["sequence"] == tall
        c.send("timeline.get", {"sequence": tall}, id=5)
        timeline = c.wait_id(5)["result"]
        assert (timeline["sequence"], timeline["sequence_format"]["width"], timeline["sequence_format"]["height"]) == (tall, 1080, 1920)
        c.send("sequences.open", {"id": "main"}, id=6)
        assert c.wait_id(6)["result"]["sequence"] == "main"
        c.send("sequences.delete", {"id": tall}, id=7)
        assert c.wait_id(7)["result"]["warnings"] == [], "delete failed"
        assert not (WARM / "sequences" / tall).exists() and (trash / tall / "edits.json").is_file()
        c.send("sequences.list", id=8)
        listed = c.wait_id(8)["result"]
        assert ([s["id"] for s in listed["sequences"]], listed["open"]) == (["main"], "main"), listed
    finally:
        c.close()
        shutil.rmtree(trash, ignore_errors=True)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
