#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app/.build/debug/thegraycut"
ENV_FILE = ROOT / ".env"
MANIFEST = ROOT / "fixtures/cmux/manifest.json"


def load_key() -> str:
    for line in ENV_FILE.read_text().splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip() == "ELEVENLABS_API_KEY":
            key = value.strip().strip("\"'")
            if key:
                return key
    raise RuntimeError(f"ELEVENLABS_API_KEY is missing from {ENV_FILE}")


def patterns(secret: str) -> dict[str, bytes]:
    values = {
        "raw": secret,
        "percent": quote(secret, safe=""),
        "base64": base64.b64encode(secret.encode()).decode(),
        "json": json.dumps(secret)[1:-1],
    }
    return {name: value.encode() for name, value in values.items() if value}


def matches(data: bytes, needles: dict[str, bytes]) -> list[str]:
    return [name for name, needle in needles.items() if needle in data]


def scan_file(path: Path, needles: dict[str, bytes]) -> list[str]:
    overlap = max(map(len, needles.values())) - 1
    found: set[str] = set()
    previous = b""
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            data = previous + chunk
            found.update(matches(data, needles))
            previous = data[-overlap:] if overlap else b""
    return sorted(found)


def scan_tree(root: Path, needles: dict[str, bytes], since: float | None = None) -> tuple[list[str], list[str]]:
    leaks: list[str] = []
    errors: list[str] = []
    if not root.exists():
        return leaks, errors
    for directory, _, filenames in os.walk(root):
        for filename in filenames:
            path = Path(directory) / filename
            if path.is_symlink():
                continue
            try:
                stat = path.stat()
                if not path.is_file() or (since is not None and stat.st_mtime < since - 1):
                    continue
                found = scan_file(path, needles)
                if found:
                    leaks.append(f"{path} ({', '.join(found)})")
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as error:
                errors.append(f"{path}: {error}")
    return leaks, errors


class ArgvSampler:
    def __init__(self, needles: dict[str, bytes]) -> None:
        self.needles = needles
        self.leaks: set[str] = set()
        self.samples = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()

    def _run(self) -> None:
        while not self._stop.is_set():
            result = subprocess.run(
                ["/bin/ps", "-axo", "pid=,ppid=,command="],
                capture_output=True,
                check=False,
            )
            self.samples += 1
            self.leaks.update(matches(result.stdout, self.needles))
            self._stop.wait(0.02)


def run_drive(
    label: str,
    key: str,
    project: Path,
    script: str,
    media: str,
    expect_success: bool,
    timeout: float,
) -> tuple[list[str], float, float]:
    needles = patterns(key)
    command = [
        str(APP),
        "--drive",
        "--engine",
        "elevenlabs",
        "--api-key-stdin",
        "--project",
        str(project),
        "--script",
        script,
        "--inputs",
        media,
    ]
    environment = os.environ.copy()
    environment.pop("ELEVENLABS_API_KEY", None)
    started = time.time()
    process = subprocess.Popen(
        command,
        cwd=ROOT,
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    sampler = ArgvSampler(needles)
    sampler.start()
    try:
        stdout, stderr = process.communicate((key + "\n").encode(), timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
        raise RuntimeError(f"{label} run timed out after {timeout:.0f}s")
    finally:
        sampler.stop()
    ended = time.time()

    failures: list[str] = []
    expected_code = 0 if expect_success else 1
    if process.returncode != expected_code:
        failures.append(f"{label} run exited {process.returncode}, expected {expected_code}")
    for stream_name, data in (("app stdout", stdout), ("app stderr", stderr)):
        found = matches(data, needles)
        if found:
            failures.append(f"{label} {stream_name} contained {', '.join(found)} key data")
    if sampler.leaks:
        failures.append(
            f"{label} process command lines contained {', '.join(sorted(sampler.leaks))} key data"
        )
    print(
        f"{'PASS' if not failures else 'FAIL'}  {label}: rc={process.returncode}, "
        f"argv samples={sampler.samples}, duration={ended - started:.1f}s"
    )
    return failures, started, ended


def unified_logs(started: float, ended: float) -> bytes:
    start = datetime.fromtimestamp(started).strftime("%Y-%m-%d %H:%M:%S")
    end = datetime.fromtimestamp(ended + 1).strftime("%Y-%m-%d %H:%M:%S")
    predicate = (
        'process == "thegraycut" OR process CONTAINS[c] "python" OR '
        'process == "uv" OR process == "ffmpeg" OR process == "ffprobe"'
    )
    result = subprocess.run(
        ["/usr/bin/log", "show", "--start", start, "--end", end, "--style", "compact", "--predicate", predicate],
        capture_output=True,
        check=False,
        timeout=120,
    )
    if result.returncode:
        raise RuntimeError(f"log show failed with exit code {result.returncode}")
    return result.stdout + result.stderr


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit API-key leakage across real app runs")
    parser.add_argument("--timeout", type=float, default=900)
    args = parser.parse_args()

    if not APP.is_file():
        raise RuntimeError(f"build the app first: {APP} does not exist")
    real_key = load_key()
    fake_key = f"graycut-invalid-{secrets.token_urlsafe(24)}"
    manifest = json.loads(MANIFEST.read_text())
    script = manifest["script_path"]
    media = manifest["media"][-1]["path"]
    for path in (script, media):
        if not Path(path).is_file():
            raise RuntimeError(f"fixture is missing: {path}")

    audit_started = time.time()
    temp_dir = Path(tempfile.gettempdir())
    old_drive_dirs = set(temp_dir.glob("graycut-drive-*"))
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="graycut-api-key-audit-") as raw_root:
        root = Path(raw_root)
        canary = f"graycut-scanner-canary-{secrets.token_urlsafe(12)}"
        canary_file = root / "negative-control"
        canary_file.write_text(canary)
        found = scan_file(canary_file, patterns(canary))
        canary_file.unlink()
        if "raw" not in found:
            failures.append("negative control: scanner did not find a planted secret")
        print(f"{'PASS' if 'raw' in found else 'FAIL'}  negative control: planted secret detected")

        evidence: list[tuple[str, dict[str, bytes], float, float]] = []
        failed_run, failed_start, failed_end = run_drive(
            "rejected-key run",
            fake_key,
            root / "failure-project",
            script,
            media,
            False,
            args.timeout,
        )
        failures.extend(failed_run)
        evidence.append(("rejected-key", patterns(fake_key), failed_start, failed_end))

        successful_run, success_start, success_end = run_drive(
            "real-key run",
            real_key,
            root / "success-project",
            script,
            media,
            True,
            args.timeout,
        )
        failures.extend(successful_run)
        evidence.append(("real-key", patterns(real_key), success_start, success_end))

        scan_roots = [
            (root, None),
            (temp_dir, audit_started),
            (Path.home() / "Library/Preferences", audit_started),
            (Path.home() / "Library/Logs/DiagnosticReports", audit_started),
        ]
        for label, needles, started, ended in evidence:
            for scan_root, since in scan_roots:
                leaks, errors = scan_tree(scan_root, needles, since)
                failures.extend(f"{label} file leak: {leak}" for leak in leaks)
                failures.extend(f"{label} unreadable audit file: {error}" for error in errors)
            logs = unified_logs(started, ended)
            found_logs = matches(logs, needles)
            if found_logs:
                failures.append(
                    f"{label} unified logs contained {', '.join(found_logs)} key data"
                )

    for path in set(temp_dir.glob("graycut-drive-*")) - old_drive_dirs:
        shutil.rmtree(path, ignore_errors=True)

    if failures:
        print("\nCREDENTIAL AUDIT FAILED")
        for failure in failures:
            print(f"- {failure}")
        return 1
    print("\nCREDENTIAL AUDIT PASS — no key found in files, output, argv, crash reports, or unified logs.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"CREDENTIAL AUDIT ERROR — {error}")
        raise SystemExit(1)
