import asyncio
import io
import json
import unittest
from unittest.mock import AsyncMock, patch

from claude_agent_sdk import ResultMessage, SystemMessage

from graycut.ai_provider import ProviderError, _claude, _codex, _validate_effort, model_choices, preflight
from graycut.server import Server


class EffortTests(unittest.TestCase):
    def test_provider_catalogs_preserve_model_specific_levels(self):
        claude = [{"value": "opus", "resolvedModel": "claude-opus", "supportsEffort": True,
                   "supportedEffortLevels": ["low", "high", "max"]}, {"value": "haiku"}]
        codex = [{"model": "chosen", "supportedReasoningEfforts": [
            {"reasoningEffort": "minimal"}, {"reasoningEffort": "ultra"}], "defaultReasoningEffort": "minimal"}]
        self.assertEqual(model_choices("claude", claude)[1]["efforts"], [])
        self.assertEqual(model_choices("codex", codex)[0]["efforts"], ["minimal", "ultra"])
        _validate_effort("claude", "claude-opus", "max", claude)
        _validate_effort("codex", "chosen", "ultra", codex)
        for provider, model, effort, catalog in [("claude", "opus", "ultra", claude),
                                                ("claude", "haiku", "high", claude),
                                                ("codex", "chosen", "max", codex)]:
            with self.assertRaises(ProviderError):
                _validate_effort(provider, model, effort, catalog)

    def test_claude_receives_effort_and_rejects_unsupported_before_query(self):
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.get_server_info.return_value = {"models": [
            {"value": "opus", "supportedEffortLevels": ["low", "max"]}]}

        async def messages():
            yield SystemMessage("init", {"model": "claude-opus", "tools": []})
            yield ResultMessage("success", 1, 1, False, 1, "test")

        client.receive_response = messages
        config = {"executable": "claude", "model": "opus", "effort": "max",
                  "tools": [], "action": "run", "prompt": "Edit"}
        with patch("claude_agent_sdk.ClaudeSDKClient", return_value=client) as factory, patch("graycut.ai_provider._emit"):
            asyncio.run(_claude(config, None))
            self.assertEqual(factory.call_args.args[0].effort, "max")
            client.query.assert_awaited_once_with("Edit")
            client.query.reset_mock()
            with self.assertRaises(ProviderError):
                asyncio.run(_claude({**config, "effort": "ultra"}, None))
            client.query.assert_not_awaited()

    def test_codex_sends_effort_on_turn_checks_catalog_and_reports_token_usage(self):
        USAGE = {"inputTokens": 1200, "cachedInputTokens": 900, "outputTokens": 30, "reasoningOutputTokens": 10}

        async def exercise(effort):
            queue = asyncio.Queue()
            sent = []
            proc = AsyncMock()
            proc.returncode = 0

            def write(line):
                message = json.loads(line)
                sent.append(message)
                if "id" not in message:
                    return
                method = message["method"]
                if method == "model/list":
                    result = {"data": [{"model": "chosen", "supportedReasoningEfforts": [
                        {"reasoningEffort": "ultra"}]}], "nextCursor": None}
                elif method == "config/read":
                    command = process.call_args.args
                    features = {value.split(".", 1)[1].split("=", 1)[0]: False
                                for value in command if value.startswith("features.") and value.endswith("=false")}
                    result = {"config": {"agents": {"enabled": False}, "features": features}}
                elif method == "thread/start":
                    result = {"model": "chosen", "thread": {"id": "thread"}}
                else:
                    result = {}
                queue.put_nowait(json.dumps({"id": message["id"], "result": result}).encode())
                if method == "turn/start":
                    queue.put_nowait(json.dumps({"method": "thread/tokenUsage/updated", "params": {
                        "threadId": "thread", "turnId": "turn", "tokenUsage": {"total": USAGE, "last": USAGE}}}).encode())
                    queue.put_nowait(json.dumps({"method": "turn/completed", "params": {
                        "turn": {"status": "completed"}}}).encode())

            proc.stdin.write = write
            proc.stdout.readline.side_effect = queue.get
            config = {"executable": "codex", "model": "chosen", "effort": effort,
                      "tools": [], "action": "run", "prompt": "Edit"}
            with patch("graycut.ai_provider._check_codex_protocol", new_callable=AsyncMock), \
                    patch("asyncio.create_subprocess_exec", return_value=proc) as process, \
                    patch("graycut.ai_provider._emit"):
                if effort == "max":
                    with self.assertRaises(ProviderError):
                        await _codex(config, None)
                    self.assertFalse(any(m["method"] == "thread/start" for m in sent))
                else:
                    self.assertEqual((await _codex(config, None))["usage"], USAGE)
                    turn = next(m["params"] for m in sent if m["method"] == "turn/start")
                    if effort is None:
                        self.assertNotIn("effort", turn)
                    else:
                        self.assertEqual(turn["effort"], effort)

        for effort in ["ultra", "max", None]:
            asyncio.run(exercise(effort))

    def test_preflight_and_cache_use_selected_effort(self):
        def provider(name, prompt, tools, call, **kwargs):
            self.assertEqual(kwargs["effort"], "max")
            sample = call("inspect_sample", {})["content"]
            call("report_sample", {"nonce": sample[0]["text"].split(": ")[1],
                                   "colors_top_to_bottom": ["red", "green", "blue"]})
            return {"model": "opus", "version": "test"}

        with patch("graycut.ai_provider.run_provider", side_effect=provider):
            self.assertEqual(preflight("claude", "opus", effort="max")["effort"], "max")
        with patch("graycut.ai_provider.detect", return_value={"path": "claude", "version": "test"}), \
                patch("graycut.ai_provider.preflight", return_value={}) as check:
            server = Server(io.StringIO())
            for effort in ["low", "max", "low"]:
                server.m_ai_check({"provider": "claude", "model": "opus", "effort": effort})
            self.assertEqual([c.kwargs["effort"] for c in check.call_args_list], ["low", "max"])


if __name__ == "__main__":
    unittest.main()
