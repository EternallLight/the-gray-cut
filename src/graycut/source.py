from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict
from pathlib import Path

from .asr import transcribe, vocab_key, voiced_part
from .ingest import ingest, media_facts
from .models import Asset, EditSegment, Label, SpokenToken
from .pipeline import AlignState
from .scorer import ScoringContext
from .store import atomic_write
from .words import source_words


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def save_generation(project, assets, spoken, regions, engine, model, vocabulary):
    data = {"schema_version": 1, "assets": [asdict(a) for a in assets],
            "words": {aid: [{k: v for k, v in asdict(w).items() if k != "voiced"} for w in words]
                      for aid, words in spoken.items()},
            "regions": regions, "engine": engine, "model": model,
            "vocabulary": list(vocabulary), "vocabulary_key": vocab_key(vocabulary)}
    generation = _digest(data)
    path = Path(project) / "sources" / f"{generation}.json"
    if not path.exists():
        atomic_write(path, data)
    load_generation(project, generation)
    return generation


def load_generation(project, generation, *, verify_media=False):
    if not isinstance(generation, str) or not re.fullmatch(r"[a-f0-9]{64}", generation):
        raise ValueError("Invalid source generation ID")
    path = Path(project) / "sources" / f"{generation}.json"
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or data.get("schema_version") != 1 or _digest(data) != generation:
            raise ValueError("Source generation content does not match its identity")
        assets = [Asset(**a) for a in data["assets"]]
        by_id = {a.id: a for a in assets}
        if len(by_id) != len(assets) or not assets:
            raise ValueError("Source assets must have distinct IDs")
        spoken = {aid: [SpokenToken(**{**w, "label": Label(w.get("label", "uncertain"))})
                        for w in words] for aid, words in data["words"].items()}
        if set(spoken) != set(by_id) or set(data["regions"]) != set(by_id):
            raise ValueError("Source word streams and assets do not match")
        for asset in assets:
            if not math.isfinite(asset.duration_s) or asset.duration_s <= 0:
                raise ValueError("Invalid source duration")
            previous = -1.0
            for index, word in enumerate(spoken[asset.id]):
                if word.idx != index or word.asset_id != asset.id or not isinstance(word.text, str):
                    raise ValueError("Source word identities are inconsistent")
                if not (math.isfinite(word.start) and math.isfinite(word.end)
                        and 0 <= word.start < word.end <= asset.duration_s + 0.05
                        and previous <= word.start):
                    raise ValueError("Invalid source word timing")
                previous = word.start
            for start, end in data["regions"][asset.id]:
                if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
                    raise ValueError("Invalid source speech interval")
            if verify_media and media_facts(Path(asset.path))['sha256'] != asset.sha256:
                raise ValueError(f"Source media changed: {asset.filename}")
            before = ""
            for word in spoken[asset.id]:
                word.voiced = voiced_part(word.start, word.end, data["regions"][asset.id], before)
                before = word.text
        return data, assets, spoken
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError(f"Cannot load source generation {generation}: {exc}") from exc


def prepare_sources(inputs, project, engine, model, vocabulary, log=print, cancel=None):
    if cancel is not None:
        return _prepare_in_process(_prepare_sources, (inputs, project, engine, model, vocabulary),
                                   engine, log, cancel)
    return _prepare_sources(inputs, project, engine, model, vocabulary, log)


def _prepare_sources(inputs, project, engine, model, vocabulary, log, cancel=None):
    log("Preparing raw source media…")
    assets = ingest(inputs, Path(project) / "cache", cancel)
    spoken, regions = {}, {}
    for asset in assets:
        log(f"Transcribing the complete source: {asset.filename}")
        spoken[asset.id], regions[asset.id] = transcribe(
            asset.id, asset.wav_path, asset.sha256, "", Path(project) / "cache", model, engine,
            vocabulary, full_source=True)
    return save_generation(project, assets, spoken, regions, engine, model, vocabulary)


def _prepare_worker(connection, prepare, args, engine, key, stop):
    import os
    import sys
    import threading
    import time
    from . import credentials
    from .ai_provider import _watch_parent
    from .asr import EngineFailure
    from .cancel import CancelToken
    from .edits import HistoryError

    os.setsid()
    threading.Thread(target=_watch_parent, args=(os.getppid(),), daemon=True).start()
    if key:
        credentials.set_api_key(engine, key)
    os.dup2(2, 1)
    sys.stderr = credentials.RedactingStream(sys.stderr)
    sys.stdout = sys.stderr
    cancel = CancelToken()

    def watch_cancel():
        while not stop.value:
            time.sleep(0.05)
        cancel.cancel()

    threading.Thread(target=watch_cancel, daemon=True).start()
    try:
        try:
            result = prepare(*args, log=lambda message: connection.send({'progress': str(message)}),
                             cancel=cancel)
            event = {'result': result}
        except Exception as exc:
            event = {'error': credentials.redact(str(exc)), 'kind': exc.kind if isinstance(exc, EngineFailure) else None,
                     'missing_key': isinstance(exc, credentials.MissingAPIKey),
                     'history_error': isinstance(exc, HistoryError)}
        connection.send(event)
        connection.recv()
    finally:
        connection.close()


def _prepare_in_process(prepare, args, engine, log, cancel):
    import errno
    import multiprocessing
    import queue
    import signal
    import socket
    import threading
    from . import credentials
    from .ai_provider import _signal_groups, _worker_process_groups
    from .asr import EngineFailure
    from .edits import HistoryError

    cancel.check()
    key = credentials.get_api_key(engine) if credentials.has_api_key(engine) else None
    context = multiprocessing.get_context('spawn')
    reader, writer = context.Pipe()
    stop = context.RawValue('b', 0)
    process = context.Process(target=_prepare_worker, args=(writer, prepare, args, engine, key, stop))
    events = queue.Queue()

    def receive():
        try:
            while True:
                event = reader.recv()
                events.put(event)
                if 'progress' not in event:
                    return
        except Exception as exc:
            events.put({'error': credentials.redact(f'Source preparation could not read a result: {exc}')})

    receiver = threading.Thread(target=receive, daemon=True)
    try:
        process.start()
        writer.close()
        receiver.start()
        while True:
            cancel.check()
            try:
                event = events.get(timeout=0.1)
            except queue.Empty:
                if not process.is_alive():
                    raise RuntimeError('Source preparation exited without a result')
                continue
            cancel.check()
            if 'progress' in event:
                log(event['progress'])
            elif 'result' in event:
                reader.send(None)
                return event['result']
            elif event.get('history_error'):
                raise HistoryError(event['error'])
            elif event.get('missing_key'):
                raise credentials.MissingAPIKey(engine, event['error'])
            else:
                error = EngineFailure(event['error']) if event.get('kind') else RuntimeError(event['error'])
                if event.get('kind'):
                    error.kind = event['kind']
                raise error
    finally:
        writer.close()
        if process.pid is not None:
            groups = _worker_process_groups(process.pid)
            stop.value = 1
            process.join(timeout=0.2)
            if process.is_alive():
                process.terminate()
            _signal_groups(groups, signal.SIGTERM)
            process.join(timeout=2)
            _signal_groups(groups, signal.SIGKILL)
            if process.is_alive():
                process.kill()
            process.join(timeout=2)
        if receiver.ident is not None:
            if receiver.is_alive():
                with socket.fromfd(reader.fileno(), socket.AF_UNIX, socket.SOCK_STREAM) as channel:
                    try:
                        channel.shutdown(socket.SHUT_RDWR)
                    except OSError as exc:
                        if exc.errno != errno.ENOTCONN:
                            raise
            receiver.join(timeout=2)
        reader.close()
        process.close()
        cancel.check()


def source_state(project, generation, *, verify_media=False):
    data, assets, spoken = load_generation(project, generation, verify_media=verify_media)
    by_id = {a.id: a for a in assets}
    state = AlignState(assets, by_id, [], [], {}, spoken, data["regions"], [],
                       ScoringContext(spoken, [], {}, by_id), source_words(spoken))
    base = [EditSegment(a.id, None, 0.0, a.duration_s, 0, 0, 1.0,
                        seg_id=f"source:{index}", kind="source", boundary_source="source-edge")
            for index, a in enumerate(assets)]
    return state, base
