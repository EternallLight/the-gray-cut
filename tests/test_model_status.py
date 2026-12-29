"""model_status/download_model (packaged-app plan): HF-cache checks without network.

huggingface_hub reads HF_HOME and HF_HUB_OFFLINE into module constants at IMPORT
time, and graycut.asr imports it lazily — so the offline guard must predate the
first model_status/download_model call. That is why HF_HOME + HF_HUB_OFFLINE are
set below at module load, before anything can import huggingface_hub. HF_HUB_OFFLINE=1
is the hard guarantee that no test here can ever reach the network for the 1.8 GB
model; a temp HF_HOME keeps the checks off the real cache. Every test drives the
real snapshot_download against a fake cache — realistic, but never online.
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

_HF_HOME = tempfile.mkdtemp(prefix="graycut-hf-")
os.environ["HF_HOME"] = _HF_HOME
os.environ["HF_HUB_OFFLINE"] = "1"

REPO = "mlx-community/whisper-large-v3-turbo"


def _fake_hf_snapshot(home: Path, repo: str, weights: bool = True) -> Path:
    """Minimal HF cache layout: hub/models--{org}--{name}/snapshots/<rev>/ + refs/main.
    weights=False simulates an interrupted download: config.json cached, no weights —
    snapshot_download(local_files_only=True) still returns that dir."""
    flat = "models--" + repo.replace("/", "--")
    rev = "0" * 40
    snap = home / "hub" / flat / "snapshots" / rev
    snap.mkdir(parents=True)
    (home / "hub" / flat / "refs").mkdir(parents=True)
    (home / "hub" / flat / "refs" / "main").write_text(rev)
    (snap / "config.json").write_text(json.dumps({"model_type": "whisper"}))
    if weights:
        (snap / "weights.safetensors").write_bytes(b"\0" * 4096)
    return snap


class _hf_env:
    """Scope a test to the shared offline HF cache: wipe the hub dir for a clean
    slate, (re)assert HF_HOME/HF_HUB_OFFLINE, and RESTORE the previous env values on
    exit — plain `del` would clobber a user's real HF_HOME/HF_HUB_OFFLINE if this
    module is ever imported into a longer-lived process. The download-proofing lives
    in the module-level env set above; this keeps each test independent."""

    def __init__(self, home: str, offline: bool = True):
        self.home = home
        self.new = {"HF_HOME": home}
        if offline:
            self.new["HF_HUB_OFFLINE"] = "1"

    def __enter__(self):
        self.old = {k: os.environ.get(k) for k in self.new}
        os.environ.update(self.new)
        shutil.rmtree(Path(self.home) / "hub", ignore_errors=True)

    def __exit__(self, *exc):
        for k, v in self.old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def test_status_present_and_absent():
    from graycut.asr import model_status
    with _hf_env(_HF_HOME):
        missing = model_status(REPO)
        assert missing == {"repo": REPO, "present": False,
                           "path": None, "size_bytes": 0}, missing
        snap = _fake_hf_snapshot(Path(_HF_HOME), REPO)
        present = model_status(REPO)
        assert present["present"] is True
        assert present["path"] == str(snap)
        assert present["size_bytes"] >= 4096, present   # follows the snapshot's files


def test_status_partial_cache_not_usable():
    """CORRUPT/PARTIAL CACHE: a snapshot with config.json but NO weights file (an
    interrupted download) is NOT a usable model — mlx_whisper's load_model reads
    config.json then weights.safetensors (falling back to weights.npz) and would
    crash. `present` must mean MLX-loadable, not 'a cache dir exists'."""
    from graycut.asr import model_status
    with _hf_env(_HF_HOME):
        _fake_hf_snapshot(Path(_HF_HOME), REPO, weights=False)
        st = model_status(REPO)
        assert st["present"] is False, st
        assert st["size_bytes"] == 0, st


def test_download_short_circuits_when_cached():
    """download_model on a cached model resolves from cache. HF_HUB_OFFLINE (frozen
    on at import) is ESSENTIAL: without it snapshot_download revalidates the real
    repo online and would start pulling 1.8 GB into the temp dir."""
    from graycut.asr import download_model
    with _hf_env(_HF_HOME):
        _fake_hf_snapshot(Path(_HF_HOME), REPO)
        beats: list[str] = []
        path = download_model(REPO, beats.append)
        assert Path(path).is_dir()
        assert beats and beats[-1] == "Whisper model ready", beats


if __name__ == "__main__":
    test_status_present_and_absent()
    test_status_partial_cache_not_usable()
    test_download_short_circuits_when_cached()
    print("model status ok")
