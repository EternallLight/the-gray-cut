from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
import queue
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import chat_pictures
from .ai_provider import WORKER_HIDDEN, _watch_parent, detect
from .context import MAX_IMAGE_BYTES
from .credentials import redact
from .graphics_adapter import VERIFIER_FILE, WorkspaceSpec
from .graphics_preview import end_group, started
from .graphics_workspace import SCRATCH, end_leftovers
from .store import atomic_write

MODEL = "claude-opus-5-5"
TOOLS = ["Read", "Write", "Edit", "Glob", "Grep", "Bash", "Agent", "Skill", "WebSearch", "WebFetch"]
CHOICE_TOOL = "mcp__graycut__return_choice"
HELPER = "GRAYCUT_GRAPHICS_HELPER"
SDK_STUB = "GRAYCUT_GRAPHICS_SDK_STUB"
TERMINAL = {"result", "choice", "error"}
WAIT = "The creator sees the choice. Stop now and wait."
RESULT_LIMIT = 4000
STATUS_LIMIT = 200
CHECK_TIMEOUT_S = 600
CHOICE_SCHEMA = {
    "type": "object",
    "properties": {
        "question": {"type": "string"},
        "options": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 4},
        "pictures": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
    },
    "required": ["question", "options"],
}


class HelperError(Exception):
    def __init__(self, kind: str, message: str, denials=(), session: str | None = None):
        super().__init__(message)
        self.kind, self.denials, self.session = kind, list(denials), session


class Worker:
    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self.messages = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        try:
            for line in self.proc.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self.messages.put(message)
        finally:
            self.messages.put({"type": "closed"})
            self.proc.wait()

    def wait(self, on_status, stop=lambda: False) -> dict | None:
        while not stop():
            try:
                message = self.messages.get(timeout=0.1)
            except queue.Empty:
                continue
            kind = message.get("type")
            if kind == "status":
                on_status(redact(str(message.get("line", ""))))
            elif kind in TERMINAL:
                return message
            elif kind == "closed":
                return {"type": "error", "kind": "failed", "message": "The graphics helper stopped without a result."}
        return None


def spawn(config: dict) -> subprocess.Popen:
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith((*WORKER_HIDDEN, "ANTHROPIC_"))}
    environment.update(config.get("environment") or {})
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    line = json.dumps({**config, "executable": detect("claude")["path"]}) + "\n"
    proc = subprocess.Popen([sys.executable, "-m", "graycut.graphics_helper"], cwd=config["workspace"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                            encoding="utf-8", start_new_session=True, env=environment)
    proc.stdin.write(line)
    proc.stdin.flush()
    return proc


def start_worker(config: dict, job_file: Path) -> Worker:
    proc = spawn(config)
    job = json.loads(Path(job_file).read_text())
    job["worker"] = {"pid": proc.pid, "pgid": proc.pid, "started": started(proc.pid)}
    atomic_write(job_file, job)
    return Worker(proc)


def read_verifier(path: Path) -> dict | None:
    try:
        found = json.loads(Path(path).read_text())
        verifier = {"pid": found["pid"], "pgid": found["pgid"], "started": found["started"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if type(verifier["pid"]) is int and type(verifier["pgid"]) is int and isinstance(verifier["started"], str):
        return verifier
    return None


def end_processes(job_file: Path, ws: Path) -> list[dict]:
    job = json.loads(Path(job_file).read_text())
    if verifier := read_verifier(Path(ws) / SCRATCH / VERIFIER_FILE):
        job["verifier"] = verifier
        atomic_write(job_file, job)
    return end_leftovers(job, ws)


def copy_picture(project: Path, ws: Path, rel: str) -> dict:
    root, path = Path(os.path.realpath(ws)), Path(ws) / rel
    if path.is_symlink():
        raise ValueError(f"{rel} is a symbolic link.")
    if not Path(os.path.realpath(path)).is_relative_to(root):
        raise ValueError(f"{rel} is outside the workspace.")
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError
            if info.st_size > MAX_IMAGE_BYTES:
                raise ValueError(f"{rel} is over 8 MB.")
            content = stream.read(MAX_IMAGE_BYTES + 1)
    except OSError:
        raise ValueError(f"{rel} is not a file in the workspace.") from None
    try:
        chat_pictures._suffix(content)
    except ValueError:
        raise ValueError(f"{rel} is not a PNG or JPEG picture.") from None
    return chat_pictures.store(project, base64.b64encode(content).decode())


def choice_options(project: Path, ws: Path, message: dict) -> tuple[list[dict], list[str]]:
    pictures = message.get("pictures") or []
    options, refused = [], []
    for number, label in enumerate(message.get("options") or []):
        part = None
        if number < len(pictures) and isinstance(pictures[number], str) and pictures[number]:
            try:
                part = copy_picture(project, ws, pictures[number])
            except ValueError as error:
                refused.append(str(error))
        options.append({"label": str(label), "picture": part})
    return options, refused


def run_checks(spec: WorkspaceSpec, ws: Path, stop=lambda: False) -> dict[str, tuple[bool | None, str | None]]:
    results = {}
    for key, (command, cwd) in spec.checks(ws).items():
        if stop():
            results[key] = (None, "The check was stopped.")
            continue
        try:
            results[key] = _check(command, cwd, stop)
        except OSError as error:
            results[key] = (None, str(error))
    return results


def _check(command: list[str], cwd: Path, stop) -> tuple[bool | None, str | None]:
    deadline = time.monotonic() + CHECK_TIMEOUT_S
    with subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, errors="replace", start_new_session=True) as proc:
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if reason := "The check was stopped." if stop() else (
                        f"The check ran longer than {CHECK_TIMEOUT_S} seconds." if time.monotonic() > deadline else None):
                    end_group(proc.pid)
                    return None, reason
    errors, output = ([line.strip() for line in text.splitlines() if line.strip()] for text in (stderr, stdout))
    failing = errors[0] if errors else output[-1] if output else f"exit code {proc.returncode}"
    return (True, None) if proc.returncode == 0 else (False, failing)


def _brief(value) -> str:
    if isinstance(value, dict):
        value = next((item for item in value.values() if isinstance(item, str)), "")
    line = next((line for line in str(value).splitlines() if line.strip()), "")
    return line.strip()[:STATUS_LIMIT]


def compose_result(text: str, *, changed: list[str], keys_added: dict[str, list[str]], denials: list,
                   generated_changed: list[str], checks: dict[str, tuple[bool | None, str | None]],
                   left_running: list[dict], logs_changed: bool, dropped=()) -> dict:
    lines = []
    if changed:
        lines.append(f"Changed scenes: {', '.join(changed)}.")
    lines += [f"Keys added to {rel}: {', '.join(keys)}." for rel, keys in keys_added.items() if keys]
    lines += list(dropped)
    if denials:
        lines.append("Auto mode denied: " + "; ".join(
            f"{denial.get('tool_name')} {_brief(denial.get('tool_input'))}".strip() for denial in denials) + ".")
    if generated_changed:
        lines.append(f"The helper changed generated files, and the next render rebuilds them: "
                     f"{', '.join(generated_changed)}.")
    for key, (ok, line) in checks.items():
        name = f"check:{key.replace('_', '-')}"
        lines.append(f"{name} passed." if ok else f"{name} failed: {line}" if ok is False else f"{name} did not run: {line}")
    if "verification degraded" in text.lower():
        lines.append("Verification degraded.")
    if left_running:
        lines.append("Processes left running in the workspace: "
                     + "; ".join(f"{entry['pid']} {entry['command']}" for entry in left_running) + ".")
    if logs_changed:
        lines.append("Both feedback logs now differ from the Codex parity lock.")
    lines += ["", "Helper's result:", text.strip()]
    return {"text": redact("\n".join(lines))[:RESULT_LIMIT], "denials": json.loads(redact(json.dumps(denials))),
            "keys_added": keys_added, "checks": {key: ok for key, (ok, _) in checks.items()},
            "generated_changed": generated_changed, "proposals": redact(text)[:RESULT_LIMIT]}


def _choice_problem(arguments: dict) -> str | None:
    question, options, pictures = arguments.get("question"), arguments.get("options"), arguments.get("pictures", [])
    if not isinstance(question, str) or not question.strip():
        return "question must be a nonempty string."
    if (not isinstance(options, list) or not 2 <= len(options) <= 4
            or not all(isinstance(option, str) and option.strip() for option in options)):
        return "options must be two to four nonempty labels."
    if not isinstance(pictures, list) or len(pictures) > len(options) or not all(isinstance(p, str) for p in pictures):
        return "pictures must be workspace paths, at most one per option, in the order of the options."
    return None


def choice_tool(chosen: dict):
    from claude_agent_sdk import tool

    @tool("return_choice", "Ask the creator to choose between two to four options. pictures[i] is the workspace "
          "path of the candidate picture for options[i]. Call it only when a choice really needs the creator, "
          "then stop.", CHOICE_SCHEMA)
    async def return_choice(arguments):
        if problem := _choice_problem(arguments):
            return {"content": [{"type": "text", "text": problem}], "is_error": True}
        chosen.update(question=arguments["question"], options=arguments["options"],
                      pictures=arguments.get("pictures", []))
        return {"content": [{"type": "text", "text": WAIT}]}

    return return_choice


def _missing(reported: list[str]) -> list[str]:
    subagent = bool({"Agent", "Task"} & set(reported))
    missing = [name for name in [*TOOLS, CHOICE_TOOL]
               if name != "Agent" and name not in reported and not (name == "WebFetch" and subagent)]
    return missing + ([] if subagent else ["Agent"])


def _module(path: str):
    spec = importlib.util.spec_from_file_location(Path(path).stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _sdk(config: dict, emit) -> None:
    import claude_agent_sdk as sdk

    client = _module(os.environ[SDK_STUB]).ClaudeSDKClient if os.environ.get(SDK_STUB) else sdk.ClaudeSDKClient
    chosen = {}
    options = sdk.ClaudeAgentOptions(
        cli_path=config.get("executable"), cwd=os.getcwd(), model=MODEL, effort="high", permission_mode="auto",
        tools=TOOLS, allowed_tools=[CHOICE_TOOL],
        mcp_servers={"graycut": sdk.create_sdk_mcp_server(name="graycut", tools=[choice_tool(chosen)])},
        strict_mcp_config=True, setting_sources=["project"], settings=json.dumps({"disableAllHooks": True}),
        system_prompt={"type": "preset", "preset": "claude_code", "append": config["instructions"]},
        resume=config.get("resume"), max_buffer_size=32 * 1024 * 1024,
    )
    session, limited, texts = config.get("resume"), False, []
    async with client(options) as running:
        await running.query(config["prompt"])
        async for message in running.receive_response():
            if isinstance(message, sdk.SystemMessage) and message.subtype == "init":
                session = message.data.get("session_id", session)
                if message.data.get("permissionMode") != "auto":
                    raise HelperError("auto_unavailable", "auto mode is not available", session=session)
                if missing := _missing(message.data.get("tools") or []):
                    raise HelperError("tools", f"The Claude CLI does not offer these tools: {', '.join(missing)}.",
                                      session=session)
            elif isinstance(message, sdk.AssistantMessage):
                limited = limited or message.error in ("rate_limit", "billing_error")
                for block in message.content:
                    if isinstance(block, sdk.TextBlock):
                        texts.append(block.text)
                        line = _brief(block.text)
                    else:
                        line = f"{block.name} {_brief(block.input)}" if isinstance(block, sdk.ToolUseBlock) else ""
                    if line.strip():
                        emit({"type": "status", "line": line.strip()})
            elif isinstance(message, sdk.RateLimitEvent):
                limited = limited or message.rate_limit_info.status == "rejected"
            elif isinstance(message, sdk.ResultMessage):
                session = message.session_id or session
                denials = message.permission_denials or []
                if message.is_error:
                    reason = message.result or "; ".join(message.errors or []) or message.subtype
                    kind = "usage_limit" if limited else "denied" if "classifier denials" in reason else "failed"
                    raise HelperError(kind, reason, denials, session)
                text = message.result or "\n".join(texts)
                emit({"type": "choice", **chosen, "text": text, "denials": denials, "session_id": session} if chosen
                     else {"type": "result", "text": text, "denials": denials, "session_id": session})
                return
    raise HelperError("failed", "The graphics helper ended without a result.", session=session)


def _emit(message: dict) -> None:
    print(json.dumps(message, allow_nan=False), flush=True)


def main() -> None:
    threading.Thread(target=_watch_parent, args=(os.getppid(),), daemon=True).start()
    config = json.loads(sys.stdin.readline())
    try:
        if os.environ.get(HELPER):
            _module(os.environ[HELPER]).run(config, _emit)
        else:
            asyncio.run(_sdk(config, _emit))
    except HelperError as error:
        _emit({"type": "error", "kind": error.kind, "message": str(error), "denials": error.denials,
               "session_id": error.session})
    except Exception as error:
        _emit({"type": "error", "kind": "failed", "message": str(error) or type(error).__name__})
    sys.stdin.read()


if __name__ == "__main__":
    main()
