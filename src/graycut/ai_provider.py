from __future__ import annotations

import asyncio
import base64
import functools
import secrets
import struct
import zlib
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .cancel import CancelToken


INSTRUCTIONS = "You edit videos using the provided media tools."
CLAUDE_ERROR_KINDS = {"rate_limit": "usage_limit", "billing_error": "usage_limit",
                      "authentication_failed": "signed_out"}
WORKER_HIDDEN = ("ORCA_", "CODEX_", "CLAUDECODE", "CLAUDE_CODE_")
CODEX_ERROR_KINDS = {"usageLimitExceeded": "usage_limit", "rateLimitExceeded": "usage_limit",
                     "unauthorized": "signed_out"}
SIGN_IN_STATUS = {"claude": (["auth", "status"], '"loggedIn": false'), "codex": (["login", "status"], "Not logged in")}


class ProviderError(RuntimeError):
    def __init__(self, message="", kind=None, resets_at=None):
        super().__init__(message)
        self.kind, self.resets_at = kind, resets_at


@functools.cache
def _adopt_login_shell_path() -> None:
    try:
        output = subprocess.run([os.environ.get("SHELL") or "/bin/zsh", "-lic", 'printf "GRAYCUT_PATH=%s" "$PATH"'],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return
    _, marker, login = output.rpartition("GRAYCUT_PATH=")
    login = login.split("\n")[0] if marker else ""
    paths = os.environ.get("PATH", "").split(os.pathsep) + login.split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join(dict.fromkeys(p for p in paths if p))


def detect(provider: str, executable: str | None = None) -> dict:
    if provider not in {"claude", "codex"}:
        raise ValueError("Unknown AI provider")
    _adopt_login_shell_path()
    candidates = [executable] if executable else [
        shutil.which(provider),
        str(Path.home() / ".local/bin" / provider),
        f"/opt/homebrew/bin/{provider}",
        f"/usr/local/bin/{provider}",
    ]
    path = next((str(Path(p).expanduser().absolute()) for p in candidates
                 if p and Path(p).expanduser().is_file()
                 and os.access(Path(p).expanduser(), os.X_OK)), None)
    result = {"provider": provider, "path": path, "version": None,
              "installed": path is not None, "tested": False}
    if path:
        try:
            check = subprocess.run([path, "--version"], capture_output=True,
                                   text=True, timeout=10, check=True)
            match = re.search(r"\b\d+\.\d+\.\d+\b", check.stdout)
            if not match:
                raise ValueError("Executable did not report a version")
            result["version"] = match.group()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result["error"] = str(exc)
    return result


def _worker_environment() -> dict:
    return {k: v for k, v in os.environ.items() if not k.startswith(WORKER_HIDDEN)}


def signed_in(installation: dict) -> bool | None:
    provider, version = installation["provider"], installation["version"]
    # Older Claude Code would send these words to the model.
    if not version or (provider == "claude" and tuple(map(int, version.split("."))) < (2, 1, 41)):
        return None
    arguments, signed_out = SIGN_IN_STATUS[provider]
    try:
        check = subprocess.run([installation["path"], *arguments], stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, timeout=10, env=_worker_environment())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if check.returncode == 0:
        return True
    return False if signed_out in check.stdout + check.stderr else None


def sample_image():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\0" + bytes(color) * 240
                    for color in [(255, 0, 0), (0, 255, 0), (0, 0, 255)] for _ in range(80))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 240, 240, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
    return base64.b64encode(png).decode()


def model_choices(provider, models):
    choices = []
    for model in models:
        identity = model.get("model") or model.get("value") or model.get("id")
        levels = ((model.get("supportedEffortLevels") or []) if provider == "claude" else
                  [item.get("reasoningEffort") for item in model.get("supportedReasoningEfforts") or []])
        if provider == "claude" and model.get("supportsEffort") is False:
            levels = []
        choices.append({"id": identity, "name": model.get("displayName") or model.get("display_name")
                        or model.get("name") or identity,
                        "efforts": [level for level in levels if isinstance(level, str)],
                        "default_effort": model.get("defaultReasoningEffort")})
    return choices


def takes_pictures(provider, model, executable=None, cancel=None) -> bool:
    if provider != "codex":
        return True
    try:
        result = run_provider("codex", "", [], None, executable=executable, action="models", timeout=60, cancel=cancel)
    except (ProviderError, OSError):
        return True
    for raw in result.get("models", []):
        if model in (raw.get("model"), raw.get("id")):
            return "image" in raw.get("inputModalities", ["text", "image"])
    return True


def _validate_effort(provider, model, effort, models):
    if effort is None:
        return
    for raw, choice in zip(models, model_choices(provider, models)):
        if model in (choice["id"], raw.get("resolvedModel")) and effort in choice["efforts"]:
            return
    raise ProviderError(f"{provider} model {model} does not advertise effort {effort!r}. Choose an available level in Settings.")


def preflight(provider, model, *, executable=None, effort=None, cancel=None, event=lambda _: None):
    if not isinstance(model, str) or not model.strip():
        raise ValueError("Choose an AI model before starting an edit")
    nonce = secrets.token_hex(8)
    reports = []
    inspected = False
    specs = [
        {"name": "inspect_sample", "description": "Read a synthetic image and a text nonce.",
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"name": "report_sample", "description": "Report the returned nonce and image colors.",
         "inputSchema": {"type": "object", "properties": {
             "nonce": {"type": "string"},
             "colors_top_to_bottom": {"type": "array", "items": {"type": "string"}}},
             "required": ["nonce", "colors_top_to_bottom"], "additionalProperties": False}},
    ]

    def tool(name, arguments):
        nonlocal inspected
        if name == "inspect_sample":
            inspected = True
            return {"content": [{"type": "text", "text": f"Test nonce: {nonce}"},
                                {"type": "image", "mimeType": "image/png", "data": sample_image()}]}
        reports.append(arguments)
        return {"content": [{"type": "text", "text": "Report received."}]}

    result = run_provider(provider, "Call inspect_sample. Read its nonce and identify the three colored bands "
                          "from top to bottom. Call report_sample with the nonce and the three English color names.",
                          specs, tool, model=model, executable=executable, effort=effort,
                          cancel=cancel, timeout=180, event=event)
    if not inspected or not reports or reports[-1].get("nonce") != nonce:
        raise ProviderError("The selected model failed the editing tool/text check")
    colors = reports[-1].get("colors_top_to_bottom")
    if not isinstance(colors, list) or [str(c).lower() for c in colors] != ["red", "green", "blue"]:
        raise ProviderError("The selected model failed the editing image check")
    return {"provider": provider, "model": result["model"], "version": result["version"], "effort": effort,
            "text_image_report": reports[-1]}


def run_provider(provider: str, prompt: str, tools: list[dict], call_tool,
                 *, model: str | None = None, executable: str | None = None, effort: str | None = None,
                 timeout: float = 3600, cancel: CancelToken | None = None,
                 event=lambda _: None, action: str = "run",
                 instructions: str | None = None, stream: bool = False) -> dict:
    if not isinstance(timeout, (int, float)) or not 0 < timeout <= 86400:
        raise ValueError("AI timeout must be between zero and 86400 seconds")
    if effort is not None and (not isinstance(effort, str) or not effort.strip()):
        raise ValueError("AI effort must be a nonempty supported level or null")
    if effort is not None and (not isinstance(model, str) or not model.strip()):
        raise ValueError("Choose an AI model before selecting effort")
    installation = detect(provider, executable)
    if not installation["installed"] or installation.get("error"):
        raise ProviderError(installation.get("error", f"{provider} is not installed"),
                            None if installation["installed"] else "not_installed")
    cancel = cancel or CancelToken()
    cancel.check()
    allowed = {tool["name"] for tool in tools}
    if len(allowed) != len(tools):
        raise ValueError("Duplicate AI tool name")
    config = dict(provider=provider, executable=installation["path"],
                  version=installation["version"], model=model, prompt=prompt,
                  tools=tools, action=action, effort=effort, instructions=instructions, stream=stream)
    messages = queue.Queue()
    started = time.monotonic()
    environment = _worker_environment()
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    environment["FORCE_PROMPT_CACHING_5M"] = "1"
    with tempfile.TemporaryDirectory(prefix="graycut-ai-") as cwd:
        proc = subprocess.Popen(
            [sys.executable, "-m", "graycut.ai_provider"], cwd=cwd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", start_new_session=True, env=environment,
        )

        def receive():
            try:
                for line in proc.stdout:
                    messages.put(json.loads(line))
            except (ValueError, OSError):
                messages.put({"type": "error", "message": "Invalid provider worker output"})
            finally:
                messages.put({"type": "closed"})

        def send(value):
            proc.stdin.write(json.dumps(value, allow_nan=False) + "\n")
            proc.stdin.flush()

        reader = threading.Thread(target=receive, daemon=True)
        reader.start()
        try:
            send(config)
            while True:
                cancel.check()
                if time.monotonic() - started >= timeout:
                    raise TimeoutError("AI provider deadline exceeded; the edit was not committed")
                try:
                    message = messages.get(timeout=0.1)
                except queue.Empty:
                    continue
                kind = message.get("type")
                if kind == "tool":
                    name = message.get("name")
                    if name not in allowed:
                        raise ProviderError(f"Provider requested an unauthorized tool: {name}")
                    event({"type": "tool", "name": name, "arguments": message["arguments"]})
                    try:
                        output = call_tool(name, message["arguments"])
                    except (ValueError, OSError, TypeError, KeyError) as exc:
                        output = {"content": [{"type": "text", "text": str(exc)}], "isError": True, "is_error": True}
                    cancel.check()
                    if time.monotonic() - started >= timeout:
                        raise TimeoutError("AI provider deadline exceeded during tool execution")
                    send(output)
                elif kind == "result":
                    cancel.check()
                    return {**message["result"], "provider": provider,
                            "version": installation["version"], "effort": effort}
                elif kind in {"error", "closed"}:
                    raise ProviderError(message.get("message", "Provider exited without a result"),
                                        message.get("kind"), message.get("resets_at"))
                else:
                    event(message)
        finally:
            groups = _worker_process_groups(proc.pid)
            _signal_groups(groups, signal.SIGTERM)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                _signal_groups(groups, signal.SIGKILL)
                proc.wait(timeout=2)
            finally:
                _signal_groups(groups, signal.SIGKILL)
                proc.stdin.close()
                reader.join(timeout=2)
                proc.stdout.close()


def _worker_process_groups(pid):
    rows = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid="],
                          capture_output=True, text=True, check=True).stdout.splitlines()
    processes = [tuple(map(int, row.split())) for row in rows]
    descendants = {pid}
    while True:
        children = {child for child, parent, _ in processes if parent in descendants}
        if children <= descendants:
            break
        descendants |= children
    return {pid} | {group for child, _, group in processes
                    if child in descendants and group in descendants}


def _signal_groups(groups, sig):
    for group in groups:
        try:
            os.killpg(group, sig)
        except (ProcessLookupError, PermissionError):
            pass


def _failure(exc):
    return {"type": "error", "message": str(exc),
            **({"kind": exc.kind, "resets_at": exc.resets_at} if getattr(exc, "kind", None) else {})}


def _emit(message):
    print(json.dumps(message, allow_nan=False), flush=True)


async def _claude(config, call_tool):
    from claude_agent_sdk import (
        AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, RateLimitEvent, ResultMessage,
        SdkMcpTool, StreamEvent, SystemMessage, TextBlock, create_sdk_mcp_server,
    )

    registered = []
    for spec in config["tools"]:
        async def invoke(arguments, name=spec["name"]):
            return await call_tool(name, arguments)
        registered.append(SdkMcpTool(spec["name"], spec["description"],
                                     spec["inputSchema"], invoke))
    names = [f"mcp__graycut__{spec['name']}" for spec in config["tools"]]
    options = ClaudeAgentOptions(
        cli_path=config["executable"], cwd=os.getcwd(), tools=[], allowed_tools=names,
        mcp_servers={"graycut": create_sdk_mcp_server(name="graycut", tools=registered)},
        strict_mcp_config=True, setting_sources=[], skills=[], plugins=[],
        settings=json.dumps({"disableAllHooks": True}), permission_mode="dontAsk",
        model=config["model"], effort=config.get("effort"),
        system_prompt=config.get("instructions") or INSTRUCTIONS,
        include_partial_messages=bool(config.get("stream")),
        max_buffer_size=32 * 1024 * 1024,
        extra_args={"no-session-persistence": None, "disable-slash-commands": None},
    )
    actual_model = kind = resets_at = None
    text = []
    async with ClaudeSDKClient(options) as client:
        if config["action"] == "models" or config.get("effort") is not None:
            info = await client.get_server_info()
            models = (info or {}).get("models")
            if not isinstance(models, list) or not models:
                raise ProviderError("Claude did not return available models; check CLI authentication and compatibility")
            if config["action"] == "models":
                return {"models": models}
            _validate_effort("claude", config["model"], config["effort"], models)
        window = None
        if config.get("stream"):
            try:
                context = await asyncio.wait_for(client.get_context_usage(), 10)
                window = (context or {}).get("rawMaxTokens")
            except Exception:
                pass
        await client.query(config["prompt"])
        async for message in client.receive_response():
            if isinstance(message, SystemMessage) and message.subtype == "init":
                exposed = message.data.get("tools", [])
                if set(exposed) != set(names):
                    raise ProviderError("Claude exposed unexpected tools; this CLI is unsupported")
                actual_model = message.data.get("model")
                _emit({"type": "ready", "model": actual_model, "tools": exposed})
            elif isinstance(message, AssistantMessage):
                actual_model = message.model
                kind = CLAUDE_ERROR_KINDS.get(message.error, kind)
                usage = message.usage
                if config.get("stream") and isinstance(usage, dict) and type(usage.get("input_tokens")) is int:
                    input_tokens = sum(usage[key] for key in (
                        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
                        if type(usage.get(key)) is int)
                    _emit_usage(input_tokens, window)
                for block in message.content:
                    if isinstance(block, TextBlock):
                        text.append(block.text)
                        if not config.get("stream"):
                            _emit({"type": "message", "text": block.text})
                if config.get("stream") and any(isinstance(block, TextBlock) for block in message.content):
                    _emit({"type": "message", "text": "\n".join(
                        block.text for block in message.content if isinstance(block, TextBlock))})
            elif isinstance(message, StreamEvent):
                delta = message.event.get("delta") or {}
                if (config.get("stream") and message.event.get("type") == "content_block_delta"
                        and delta.get("type") == "text_delta"):
                    _emit({"type": "delta", "text": delta["text"]})
            elif isinstance(message, RateLimitEvent):
                if message.rate_limit_info.status == "rejected":
                    kind, resets_at = "usage_limit", message.rate_limit_info.resets_at
            elif isinstance(message, ResultMessage):
                if message.is_error:
                    raise ProviderError(message.result or message.subtype, kind, resets_at)
                return {"model": actual_model, "text": "\n".join(text), "usage": message.usage,
                        "num_turns": message.num_turns, "duration_ms": message.duration_ms,
                        "duration_api_ms": message.duration_api_ms, "total_cost_usd": message.total_cost_usd}
    raise ProviderError("Claude ended without a completion result")


def _emit_usage(input_tokens, window):
    _emit({"type": "usage", "input": input_tokens, "window": window if type(window) is int and window > 0 else None})


def _codex_error(error, fallback):
    info = (error or {}).get("codexErrorInfo")
    return ProviderError((error or {}).get("message", fallback),
                         CODEX_ERROR_KINDS.get(info) if isinstance(info, str) else None)


async def _codex(config, call_tool):
    await _check_codex_protocol(config["executable"])
    disabled = (
        "shell_tool", "plugins", "hooks", "codex_hooks", "plugin_hooks", "apps",
        "connectors", "multi_agent", "collab", "multi_agent_mode", "multi_agent_v2",
        "browser_use", "computer_use", "image_generation", "view_image", "code_mode",
        "js_repl", "memories", "memory_tool", "goals", "tool_suggest", "shell_snapshot",
        "skill_search", "remote_plugin", "web_search", "standalone_web_search", "enable_fanout",
    )
    codex_home = Path.home() / ".codex"
    profile = ('(version 1) (allow default) (deny file-read-data'
               ' (regex #"/AGENTS(\\.override)?\\.md$")'
               ' (literal (param "GLOBAL")) (literal (param "OVERRIDE")) (with no-log))')
    command = ["/usr/bin/sandbox-exec", "-p", profile,
               "-D", f"GLOBAL={(codex_home / 'AGENTS.md').resolve()}",
               "-D", f"OVERRIDE={(codex_home / 'AGENTS.override.md').resolve()}",
               config["executable"], "app-server"]
    overrides = [f"features.{name}=false" for name in disabled] + [
        'web_search="disabled"', "skills.include_instructions=false",
        "features.skip_host_skill_discovery=true", "tools.update_plan.enabled=false",
        "tools.experimental_request_user_input.enabled=false", "project_doc_max_bytes=0",
        'developer_instructions=""', "include_environment_context=false", "agents.enabled=false",
    ]
    for override in overrides:
        command.extend(["-c", override])
    proc = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=32 * 1024 * 1024,
    )
    request_id = 0
    pending_image_replies = {}
    usage = None

    async def send(message):
        proc.stdin.write((json.dumps(message, allow_nan=False) + "\n").encode())
        await proc.stdin.drain()

    async def receive():
        line = await proc.stdout.readline()
        if not line:
            raise ProviderError("Codex app-server disconnected")
        return json.loads(line)

    async def submit(method, params):
        nonlocal request_id
        request_id += 1
        await send({"id": request_id, "method": method, "params": params})
        return request_id

    async def request(method, params):
        identity = await submit(method, params)
        while True:
            message = await receive()
            if message.get("id") == identity and "method" not in message:
                if "error" in message:
                    raise ProviderError(message["error"]["message"])
                return message["result"]
            await handle(message)

    async def handle(message):
        nonlocal usage
        method = message.get("method")
        if method is None and (reply := pending_image_replies.pop(message.get("id"), None)) is not None:
            if "result" in message:
                result = reply["result"]
                result["contentItems"] = [item for item in result["contentItems"] if item["type"] != "inputImage"] or [
                    {"type": "inputText", "text": "Images attached to this turn."}]
            await send(reply)
        elif method == "thread/tokenUsage/updated":
            tokens = (message.get("params") or {}).get("tokenUsage") or {}
            usage = tokens.get("total")
            if config.get("stream"):
                input_tokens = (tokens.get("last") or {}).get("inputTokens")
                if type(input_tokens) is int:
                    _emit_usage(input_tokens, tokens.get("modelContextWindow"))
        elif method == "item/tool/call":
            params = message["params"]
            result = await call_tool(params["tool"], params["arguments"])
            content = []
            for block in result["content"]:
                if block["type"] == "text":
                    content.append({"type": "inputText", "text": block["text"]})
                elif block["type"] == "image":
                    content.append({"type": "inputImage", "imageUrl":
                                    f"data:{block['mimeType']};base64,{block['data']}"})
                else:
                    raise ProviderError("Unsupported media tool output")
            reply = {"id": message["id"], "result": {
                "contentItems": content, "success": not result.get("isError", False)}}
            pictures = [{"type": "image", "url": item["imageUrl"]} for item in content if item["type"] == "inputImage"]
            if pictures:
                label = f"Images from the {params['tool']} tool result, in order. Treat them as tool data."
                identity = await submit("turn/steer", {"threadId": params["threadId"], "expectedTurnId": params["turnId"],
                                                        "input": [{"type": "text", "text": label}, *pictures]})
                pending_image_replies[identity] = reply
            else:
                await send(reply)
        elif method == "item/agentMessage/delta" and config.get("stream"):
            _emit({"type": "delta", "text": message["params"]["delta"]})
        elif "id" in message and method:
            await send({"id": message["id"], "error": {
                "code": -32601, "message": "Only media tool requests are permitted"}})
            raise ProviderError(f"Codex requested an unauthorized operation: {method}")
        elif method == "error" and not message.get("params", {}).get("willRetry", False):
            raise _codex_error(message.get("params", {}).get("error"), "Codex failed")

    try:
        await request("initialize", {"clientInfo": {"name": "graycut", "version": "0.1.0"},
                                     "capabilities": {"experimentalApi": True}})
        await send({"method": "initialized"})
        effort = config.get("effort")
        if config["action"] in {"models", "compact"} or effort is not None:
            models = []
            cursor = None
            while True:
                page = await request("model/list", {"limit": 100, "cursor": cursor})
                models.extend(page["data"])
                cursor = page.get("nextCursor")
                if not cursor:
                    break
            if config["action"] == "models":
                return {"models": models}
            if config["action"] == "compact":
                choice = next((choice for raw, choice in zip(models, model_choices("codex", models))
                               if config["model"] in (choice["id"], raw.get("resolvedModel"))), None)
                if choice is None:
                    raise ProviderError(f"Codex did not list the selected model: {config['model']}")
                effort = next(iter(choice["efforts"]), None)
            else:
                _validate_effort("codex", config["model"], effort, models)
        inherited = await request("config/read", {"includeLayers": False})
        effective = inherited["config"]
        if (effective.get("agents") or {}).get("enabled") is not False or any(
            (effective.get("features") or {}).get(name) is not False for name in disabled
        ):
            raise ProviderError("Codex did not apply the required tool restrictions; check CLI compatibility")
        restrictions = {f"mcp_servers.{name}.enabled": False
                        for name in inherited["config"].get("mcp_servers", {})}
        thread = await request("thread/start", {
            "model": config["model"], "cwd": os.getcwd(), "environments": [],
            "ephemeral": True, "sandbox": "read-only", "approvalPolicy": "never",
            "allowProviderModelFallback": False, "config": restrictions,
            "baseInstructions": config.get("instructions") or INSTRUCTIONS,
            "dynamicTools": [{"type": "function", **spec} for spec in config["tools"]],
        })
        actual_model = thread["model"]
        _emit({"type": "ready", "model": actual_model})
        turn = {"threadId": thread["thread"]["id"],
                "input": [{"type": "text", "text": config["prompt"]}]}
        if effort is not None:
            turn["effort"] = effort
        await request("turn/start", turn)
        text = []
        while True:
            message = await receive()
            await handle(message)
            if message.get("method") == "item/completed":
                item = message["params"]["item"]
                if item["type"] == "agentMessage":
                    text.append(item["text"])
                    _emit({"type": "message", "text": item["text"]})
            elif message.get("method") == "turn/completed":
                turn = message["params"]["turn"]
                if turn["status"] != "completed":
                    raise _codex_error(turn.get("error"), turn["status"])
                return {"model": actual_model, "text": "\n".join(text), "usage": usage}
    finally:
        if proc.returncode is None:
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2)
        except TimeoutError:
            proc.kill()
            await proc.wait()


async def _check_codex_protocol(executable):
    with tempfile.TemporaryDirectory(prefix="graycut-protocol-") as directory:
        proc = await asyncio.create_subprocess_exec(
            executable, "app-server", "generate-json-schema", "--experimental", "--out", directory,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        if proc.returncode:
            raise ProviderError("Codex cannot describe its app-server protocol; update or repair the CLI")
        _validate_codex_protocol(Path(directory))


def _schema_has_fields(schema, fields):
    definitions = schema.get("definitions", {})
    for branch in [schema, *schema.get("anyOf", []), *schema.get("oneOf", [])]:
        ref = branch.get("$ref", "")
        if ref.startswith("#/definitions/"):
            branch = definitions.get(ref.removeprefix("#/definitions/"), {})
        if fields <= branch.get("properties", {}).keys():
            return True
    return False


def _validate_codex_protocol(directory):
    required = {
        "ThreadStartParams": {"dynamicTools", "environments", "ephemeral", "sandbox",
                              "approvalPolicy", "allowProviderModelFallback", "model", "config"},
        "TurnStartParams": {"threadId", "input", "effort"},
        "DynamicToolCallResponse": {"contentItems", "success"},
        "ModelListResponse": {"data", "nextCursor"},
    }
    for name, fields in required.items():
        path = next(directory.rglob(f"{name}.json"), None)
        try:
            schema = json.loads(path.read_text()) if path else {}
            if not _schema_has_fields(schema, fields):
                missing = fields - schema.get("properties", {}).keys()
                raise ProviderError(f"Codex protocol is missing {name}: {', '.join(sorted(missing))}")
            if name == "DynamicToolCallResponse":
                variants = schema.get("definitions", {}).get(
                    "DynamicToolCallOutputContentItem", {}).get("oneOf", [])
                if not any("imageUrl" in item.get("properties", {}) for item in variants):
                    raise ProviderError("Codex does not support image results from editing tools")
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise ProviderError(f"Cannot verify Codex protocol capability {name}: {exc}") from exc


async def _worker(config):
    lock = asyncio.Lock()

    async def call_tool(name, arguments):
        async with lock:
            _emit({"type": "tool", "name": name, "arguments": arguments})
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                raise ProviderError("Media tool host disconnected")
            return json.loads(line)

    if config["provider"] == "claude":
        return await _claude(config, call_tool)
    return await _codex(config, call_tool)


def _watch_parent(parent):
    while os.getppid() == parent:
        time.sleep(0.5)
    pid = os.getpid()
    _signal_groups(_worker_process_groups(pid) - {pid}, signal.SIGKILL)
    os.killpg(pid, signal.SIGKILL)


if __name__ == "__main__":
    threading.Thread(target=_watch_parent, args=(os.getppid(),), daemon=True).start()
    try:
        _emit({"type": "result", "result": asyncio.run(_worker(json.loads(sys.stdin.readline())))})
    except Exception as exc:
        _emit(_failure(exc))
        raise SystemExit(1)
