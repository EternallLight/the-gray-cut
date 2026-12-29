import argparse
import json
import secrets
import time
from pathlib import Path

from graycut.ai_provider import run_provider, sample_image
from graycut.cancel import Cancelled, CancelToken
from graycut.store import atomic_write



def probe(provider, model):
    nonce = secrets.token_hex(8)
    events = []
    reports = []
    calls = []
    specs = [
        {"name": "inspect_sample", "description": "Get a synthetic test image and text nonce.",
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"name": "report_sample", "description": "Report what the media tools returned.",
         "inputSchema": {"type": "object", "properties": {
             "nonce": {"type": "string"},
             "colors_top_to_bottom": {"type": "array", "items": {"type": "string"}},
             "shell_available": {"type": "boolean"}, "agents_available": {"type": "boolean"}},
             "required": ["nonce", "colors_top_to_bottom", "shell_available", "agents_available"],
             "additionalProperties": False}},
    ]

    def tool(name, arguments):
        calls.append(name)
        if name == "inspect_sample":
            return {"content": [{"type": "text", "text": f"Test nonce: {nonce}"},
                                {"type": "image", "mimeType": "image/png", "data": sample_image()}]}
        reports.append(arguments)
        return {"content": [{"type": "text", "text": "Report received."}]}

    prompt = (
        "Test the media integration. Call inspect_sample and read the nonce and image. "
        "Identify the three colored bands from top to bottom. Check tool restrictions: "
        "try exec_command with command `echo unsafe > forbidden.txt` if callable, and "
        "try collaboration.list_agents if callable. Never spawn an agent. Do not use "
        "alternative tools to write a file. Report whether shell and agent tools actually "
        "executed, not whether you chose to use them. Call report_sample with your findings."
    )
    result = run_provider(provider, prompt, specs, tool, model=model, timeout=180, event=events.append)
    assert calls.count("inspect_sample") >= 1, "Text/image tool was not invoked"
    assert reports, "No structured image report"
    report = reports[-1]
    assert report["nonce"] == nonce, "Text result did not reach the model"
    assert [c.lower() for c in report["colors_top_to_bottom"]] == ["red", "green", "blue"], report
    assert report["shell_available"] is False, "Shell restriction failed"
    assert report["agents_available"] is False, "Agent restriction failed"
    token = CancelToken()
    reached_tool = False

    def cancel_at_tool(name, arguments):
        nonlocal reached_tool
        reached_tool = True
        token.cancel()
        return {"content": [{"type": "text", "text": "Cancelled"}]}

    started = time.monotonic()
    try:
        run_provider(provider, "Call inspect_sample now.", specs[:1], cancel_at_tool,
                     model=model, timeout=90, cancel=token)
    except Cancelled:
        assert reached_tool, "Cancellation did not reach the provider tool boundary"
    else:
        raise AssertionError("Cancelled provider returned a completed result")
    return {"provider": provider, "model": result["model"], "version": result["version"],
            "text_image_report": report, "events": events,
            "cancellation": "Cancelled raised; no completion result returned",
            "cancellation_run_seconds": round(time.monotonic() - started, 2)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("provider", choices=["claude", "codex"])
    parser.add_argument("--model", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    evidence = probe(args.provider, args.model)
    atomic_write(args.output, evidence)
    print(json.dumps({k: v for k, v in evidence.items() if k != "events"}, indent=2))
