"""ASR adapter (D13). Word timestamps, temperature 0, script vocab in the prompt,
no cross-chunk conditioning. Rough observations, not the oracle (Oracle findings
§3D). VAD gates hallucinations; results cached per source hash.

Engines register with `register_engine` and supply only raw words; MLX Whisper
is the "local" engine and the default."""
from __future__ import annotations

import hashlib
import math
import tempfile
import wave
from pathlib import Path
from typing import Callable, Protocol

from .ingest import AUDIO_CACHE_VERSION
from .models import SpokenToken
from .script_norm import PROMPT_WORDS
from .store import atomic_write, load_json
from .vad import last_speech_end, speech_regions

TURBO = "mlx-community/whisper-large-v3-turbo"   # phase-0 default; large-v3 = accuracy fallback

LOCAL_ENGINE = "local"          # stable identifier — persisted, sent over RPC, passed on argv
DEFAULT_ENGINE = LOCAL_ENGINE


def _snapshot_usable(path: str) -> bool:
    """MLX can load the model only if config.json AND a weights file exist —
    load_model reads config.json, then weights.safetensors, falling back to
    weights.npz. An interrupted download leaves a snapshot dir that
    snapshot_download(local_files_only=True) happily returns but MLX cannot load."""
    p = Path(path)
    return (p / "config.json").exists() and (
        (p / "weights.safetensors").exists() or (p / "weights.npz").exists())


def model_status(model: str = TURBO) -> dict:
    """Is the Whisper model USABLE from the local HF cache (config + weights, per
    _snapshot_usable) — not merely 'a cache dir exists'? Never touches the network
    (local_files_only) — safe for the initialize handshake. A local directory
    counts as a model too (transcribe accepts path_or_hf_repo) and gets the same
    usability check."""
    from huggingface_hub import snapshot_download
    if Path(model).is_dir():
        path = model
    else:
        try:
            path = snapshot_download(model, local_files_only=True)
        except (FileNotFoundError, ValueError):   # not cached / bad repo id — plain miss
            return {"repo": model, "present": False, "path": None, "size_bytes": 0}
        except Exception as e:                 # noqa: BLE001 — unreadable cache (permissions…)
            # still "not present" so the initialize handshake survives, but carry the cause
            return {"repo": model, "present": False, "path": None, "size_bytes": 0,
                    "error": f"{type(e).__name__}: {e}"}
    if not _snapshot_usable(path):             # partial/corrupt cache: re-download will heal it
        return {"repo": model, "present": False, "path": path, "size_bytes": 0}
    size = sum(f.stat().st_size for f in Path(path).rglob("*") if f.is_file())
    return {"repo": model, "present": True, "path": path, "size_bytes": size}


def download_model(model: str, progress) -> str:
    """Fetch the model snapshot, reporting coarse progress via `progress(str)`.
    tqdm_class hooks HF's own PER-FILE bars — with concurrent file downloads the
    MB figures alternate between files (accepted: this is a liveness indicator,
    not an exact meter). Throttled under a lock to ~1 report/s so the NDJSON wire
    (and the app's progress log) isn't flooded even from parallel workers."""
    import threading
    import time

    from huggingface_hub import snapshot_download
    from tqdm.auto import tqdm as _tqdm

    last = [0.0]
    lock = threading.Lock()

    class _Progress(_tqdm):
        def update(self, n=1):
            super().update(n)
            if not self.total:
                return
            now = time.monotonic()
            with lock:                       # emit under the lock: throttle + ordering
                if now - last[0] < 1.0:
                    return
                last[0] = now
                done_mb = self.n / 1e6
                total_mb = self.total / 1e6
                progress(f"downloading Whisper model: {done_mb:,.0f} / {total_mb:,.0f} MB")

    progress(f"checking Whisper model {model}…")
    path = snapshot_download(model, tqdm_class=_Progress)
    if not _snapshot_usable(path):
        raise RuntimeError(f"model download incomplete: {path} lacks config.json "
                           "or weights.safetensors/weights.npz — retry the download")
    progress("Whisper model ready")
    return path


def _raw_transcribe(wav_path: str, prompt: str, model: str, trim_to: float | None) -> dict:
    import mlx_whisper
    clip = None
    if trim_to is not None:
        import numpy as np
        from mlx_whisper.audio import load_audio
        audio = load_audio(wav_path)
        clip = audio[: int(trim_to * 16000)] if trim_to * 16000 < len(audio) else audio
    return mlx_whisper.transcribe(
        clip if clip is not None else wav_path, path_or_hf_repo=model,
        word_timestamps=True, temperature=0.0, condition_on_previous_text=False,
        initial_prompt=prompt or None, language="en")


def merge_vocab(prompt: str, vocab: list[str]) -> str:
    """Hints lead (Whisper weights the prompt head) but never take more than half
    the window, or a long list would evict the script's own terms."""
    words = " ".join(vocab).split()[: PROMPT_WORDS // 2]
    return " ".join([*words, *prompt.split()][:PROMPT_WORDS])


def _in_speech(mid: float, regions: list[tuple[float, float]], pad: float = 0.3) -> bool:
    return any(s - pad <= mid <= e + pad for s, e in regions)


MAX_WORD_S = 1.5  # no spoken word is longer; Whisper stretches ends across pauses


def clamp_word_end(start: float, end: float, regions) -> float:
    """Whisper sometimes emits pathological word ends (an 8s 'it' spanning a
    pause). Cap the end at a plausible duration and at the boundary of the VAD
    region the word starts in — a word cannot outlive its own speech region."""
    end = min(end, start + MAX_WORD_S)
    for s, e in regions or []:
        if s - 0.3 <= start <= e + 0.3:
            return min(end, max(e, start) + 0.1)
    return end


def voiced_part(start: float, end: float, regions, before: str) -> tuple[float, float] | None:
    # Whisper often starts a word after a pause inside the silence.
    heard = next(((s, min(end, e + 0.1)) for s, e in regions if start < s < end and e - s > 0.1), None)
    if heard is None or end - start > MAX_WORD_S:
        return None
    opens_sentence = not before or before.rstrip().endswith((".", "!", "?"))
    for s, e in regions:
        if s <= start <= e:
            after_other_speech = start == 0 or start - s > e - start
            if not (opens_sentence and after_other_speech and e - start <= 0.3):
                return None
    return heard


UNHEARD_MIN_S = 2.0
CLIP_PAD_S = 0.3
EDGE_SLACK_S = 0.1


def unheard_spans(raw: dict, regions) -> list[tuple[float, float]]:
    words = sorted((float(w["start"]), min(float(w["end"]), float(w["start"]) + MAX_WORD_S))
                   for seg in raw["segments"] for w in seg.get("words", []))
    spans = []
    for s, e in regions:
        cur = s
        for ws, we in words:
            if ws < e and we > s:
                if ws - cur >= UNHEARD_MIN_S:
                    spans.append((cur, ws))
                cur = max(cur, we)
        if e - cur >= UNHEARD_MIN_S:
            spans.append((cur, e))
    return spans


def _write_clip(wav_path: str, out: Path, t0: float, t1: float) -> None:
    with wave.open(wav_path, "rb") as src, wave.open(str(out), "wb") as dst:
        rate = src.getframerate()
        src.setpos(min(int(t0 * rate), src.getnframes()))
        dst.setparams(src.getparams())
        dst.writeframes(src.readframes(int((t1 - t0) * rate)))


def _crosses_sentence(words: list[dict]) -> bool:
    return any(w["word"].rstrip()[-1:] in (".", "!", "?") for w in words[:-1])


def hear_unheard(raw_transcribe: Callable[..., dict], wav_path: str, raw: dict, regions, **kw) -> dict:
    """trim.py already cuts a skipped one-sentence re-read; only longer skips need words."""
    spans = unheard_spans(raw, regions)
    if not spans:
        return raw
    words = [w for seg in raw["segments"] for w in seg.get("words", [])]
    with tempfile.TemporaryDirectory() as tmp:
        clip = Path(tmp) / "unheard.wav"
        for a, b in spans:
            t0 = max(0.0, a - CLIP_PAD_S)
            _write_clip(wav_path, clip, t0, b + CLIP_PAD_S)
            try:
                sub = raw_transcribe(str(clip), trim_to=None, **kw)
            except EngineFailure:
                continue
            shifted = [{**w, "start": float(w["start"]) + t0, "end": float(w["end"]) + t0}
                       for seg in sub["segments"] for w in seg.get("words", [])]
            heard = [w for w in shifted
                     if a - EDGE_SLACK_S <= w["start"] and (w["start"] + w["end"]) / 2 <= b]
            if _crosses_sentence(heard):
                words += heard
    return {**raw, "segments": [{"words": sorted(words, key=lambda w: float(w["start"]))}]}


def _engine_default_model(engine: str) -> str | None:
    try:
        return get_engine(engine).default_model
    except Exception:                 # noqa: BLE001 — unknown/unloadable engine: no default
        return None


def vocab_key(vocab: list[str]) -> str:
    """Stable short hash of the hints, or "" when there are none.

    Unlike the script prompt, the hints are part of the cache key: they are typed
    by hand to change what the engine hears, so an edit must re-transcribe. Hashed
    verbatim, since the engines see the terms literally and casing matters."""
    if not vocab:
        return ""
    return hashlib.sha256("\n".join(vocab).encode()).hexdigest()[:8]


def asr_cache_path(cache_dir: Path, sha: str, engine: str = DEFAULT_ENGINE,
                   model: str | None = None, vocab: list[str] = (), *, audio_timing: str = '') -> Path:
    root = cache_dir / "asr" if engine == LOCAL_ENGINE else cache_dir / "asr" / engine
    if engine != LOCAL_ENGINE and model == TURBO:   # a Whisper id means "engine default" here
        model = None
    parts = [sha[:16]]
    if audio_timing:
        parts.append(audio_timing)
    if model is not None and model != _engine_default_model(engine):
        parts.append(hashlib.sha256(model.encode()).hexdigest()[:8])
    key = vocab_key(vocab)
    if key:
        parts.append("v" + key)
    return root / (".".join(parts) + ".json")


def asr_cache_paths(cache_dir: Path, sha: str, engine: str, model: str | None, vocab: list[str] = (),
                    *, audio_timing: str = '', full_source: bool = False) -> list[Path]:
    roots = [cache_dir / "full-source", cache_dir] if full_source else [cache_dir, cache_dir / "full-source"]
    # Hosted engines ignore trim_to, so both modes share one reply; Whisper trims.
    return [asr_cache_path(root, sha, engine, model, vocab, audio_timing=audio_timing)
            for root in roots[:1 if engine == LOCAL_ENGINE else 2]]


class TranscriptionEngine(Protocol):
    """Raw words for one take, whisper-shaped and cached verbatim: {"segments":
    [{"words": [{"word", "start", "end", "probability"}, …]}, …]}."""

    name: str
    default_model: str | None

    def raw_transcribe(self, wav_path: str, *, prompt: str, model: str | None,
                       trim_to: float | None, vocab: list[str]) -> dict: ...


class UnknownEngineError(ValueError):
    """Raised for an engine identifier nothing has registered."""


# The RPC layer maps `kind` straight to a wire code, so failures are never told
# apart by matching on message text.
MISSING_KEY = "missing_key"
AUTH_REJECTED = "auth_rejected"
UNREACHABLE = "unreachable"
RATE_LIMITED = "rate_limited"
SERVICE_ERROR = "service_error"
REQUEST_REJECTED = "request_rejected"


class EngineFailure(Exception):
    """A transcription engine could not produce words; `kind` selects the wire
    code. SERVICE_ERROR is the default because an unclassified hosted failure is
    indistinguishable from one."""

    kind = SERVICE_ERROR


class LocalWhisperEngine:
    """MLX Whisper, in-process (D13) — the historical and default behaviour."""

    name = LOCAL_ENGINE
    default_model = TURBO

    def raw_transcribe(self, wav_path: str, *, prompt: str, model: str | None,
                       trim_to: float | None, vocab: list[str] = ()) -> dict:
        # module-level lookup, not a captured reference: tests substitute
        # asr._raw_transcribe to count real transcriptions without MLX
        return _raw_transcribe(wav_path, merge_vocab(prompt, vocab), model or TURBO, trim_to)


_ENGINES: dict[str, Callable[[], TranscriptionEngine]] = {}

# Imported on demand so the local path never loads hosted transport code.
_LAZY_ENGINE_MODULES = {"elevenlabs": "graycut.asr_elevenlabs"}


def _register_lazy(name: str) -> None:
    module = _LAZY_ENGINE_MODULES.get(name)
    if module is None or name in _ENGINES:
        return
    import importlib
    importlib.import_module(module)


def register_engine(name: str, factory: Callable[[], TranscriptionEngine]) -> None:
    """Make an engine selectable by identifier. `factory` is called per
    transcription, so an engine may hold per-run state (a client, a key)."""
    _ENGINES[name] = factory


def engine_names() -> list[str]:
    """Every selectable engine identifier; forces the lazy imports."""
    for name in _LAZY_ENGINE_MODULES:
        _register_lazy(name)
    return sorted(_ENGINES)


def get_engine(name: str | None = None) -> TranscriptionEngine:
    """Resolve an engine identifier, or fail naming it and the ones that exist."""
    name = name or DEFAULT_ENGINE
    _register_lazy(name)
    factory = _ENGINES.get(name)
    if factory is None:
        raise UnknownEngineError(
            f"unknown transcription engine {name!r} — available engines: "
            f"{', '.join(engine_names()) or '(none registered)'}")
    return factory()


register_engine(LocalWhisperEngine.name, LocalWhisperEngine)


def resolve_model(eng: TranscriptionEngine, model: str | None) -> str | None:
    """TURBO is a Whisper repo id, so for a non-local engine it means "the caller
    chose nothing" and the engine's own default wins."""
    if model is None or (eng.name != LOCAL_ENGINE and model == TURBO):
        return eng.default_model
    return model


def _finite_cache_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return False
    try:
        return math.isfinite(float(value))
    except (ValueError, OverflowError):
        return False


def _validate_cache(raw) -> None:
    if not isinstance(raw, dict) or not isinstance(raw.get("segments"), list):
        raise ValueError("ASR cache needs a segments list")
    for segment in raw["segments"]:
        if not isinstance(segment, dict) or not isinstance(segment.get("words"), list):
            raise ValueError("ASR cache segment needs a words list")
        for word in segment["words"]:
            if not isinstance(word, dict) or not isinstance(word.get("word"), str):
                raise ValueError("ASR cache word needs text")
            values = [word.get("start"), word.get("end"), word.get("probability", 0.0)]
            if not all(_finite_cache_number(value) for value in values):
                raise ValueError("ASR cache word needs finite times and confidence")
            if float(word["start"]) < 0 or float(word["end"]) < 0:
                raise ValueError("ASR cache word times must be nonnegative")
    regions = raw.get("_regions", [])
    if not isinstance(regions, list):
        raise ValueError("ASR cache needs a speech regions list")
    for region in regions:
        if not isinstance(region, (list, tuple)) or len(region) != 2:
            raise ValueError("ASR cache speech region needs two times")
        if not all(isinstance(t, (int, float)) and _finite_cache_number(t) for t in region):
            raise ValueError("ASR cache speech region needs finite times")
        if not 0 <= region[0] <= region[1]:
            raise ValueError("ASR cache speech region times are out of order")


def load_asr_cache(path: Path) -> dict | None:
    return load_json(path, validate=_validate_cache, strict_quarantine=True)


def _raw_transcribe_in_child(engine: str, wav_path: str, kw: dict, *, log, cancel) -> dict:
    return get_engine(engine).raw_transcribe(wav_path, **kw)


def _cancellable(eng: TranscriptionEngine, cancel) -> Callable[..., dict]:
    if cancel is None or eng.name == LOCAL_ENGINE:
        return eng.raw_transcribe
    from . import source

    def raw_transcribe(wav_path: str, **kw) -> dict:
        return source._prepare_in_process(_raw_transcribe_in_child, (eng.name, wav_path, kw),
                                          eng.name, lambda message: None, cancel)
    return raw_transcribe


def _fresh_raw(eng: TranscriptionEngine, wav_path: str, prompt: str, model: str | None,
               vocab: list[str], full_source: bool, cancel) -> dict:
    raw_transcribe = _cancellable(eng, cancel)
    regions = speech_regions(wav_path)
    end = last_speech_end(regions, fallback=1e9)
    raw = raw_transcribe(wav_path, prompt=prompt, model=model,
                         trim_to=None if full_source else end + 0.5,
                         vocab=vocab)
    raw = hear_unheard(raw_transcribe, wav_path, raw, regions, prompt="", model=model, vocab=vocab)
    raw["_regions"] = regions
    _validate_cache(raw)
    return raw


def transcribe(asset_id: str, wav_path: str, sha: str, prompt: str,
               cache_dir: Path, model: str | None = TURBO,
               engine: str = DEFAULT_ENGINE,
               vocab: list[str] = (), *, full_source: bool = False,
               cancel=None) -> tuple[list[SpokenToken], list]:
    eng = get_engine(engine)          # resolve first: an unknown name fails before any work
    model = resolve_model(eng, model)
    timing = AUDIO_CACHE_VERSION if str(wav_path).endswith(f'.{AUDIO_CACHE_VERSION}.16k.wav') else ''
    cache, *shared = asr_cache_paths(cache_dir, sha, eng.name, model, vocab,
                                     audio_timing=timing, full_source=full_source)
    raw = load_asr_cache(cache)
    if raw is None:
        raw = next(filter(None, map(load_asr_cache, shared)), None) or _fresh_raw(
            eng, wav_path, prompt, model, vocab, full_source, cancel)
        atomic_write(cache, raw)

    regions = raw.get("_regions", [])
    spoken, idx, before = [], 0, ""
    for seg in raw["segments"]:
        for w in seg.get("words", []):
            start, end_t = float(w["start"]), float(w["end"])
            voiced = None
            if not full_source:
                voiced = voiced_part(start, end_t, regions, before)
                end_t = clamp_word_end(start, end_t, regions)
            before = w["word"]
            if end_t - start <= 0:            # zero-duration hallucination (phase-0 §3e)
                continue
            if not full_source and "_regions" in raw and not (
                    _in_speech(start, regions) or _in_speech((start + end_t) / 2, regions)):
                continue                      # word outside any speech region
            spoken.append(SpokenToken(
                idx=idx, asset_id=asset_id, start=start, end=end_t,
                text=w["word"], confidence=float(w.get("probability", 0.0)), voiced=voiced))
            idx += 1
    return spoken, regions
