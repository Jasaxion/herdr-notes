"""Tests for Herdr CLI bridge, OSC 52 clipboard, and safe Agent paste/send guards."""

import json
import unittest

from herdr_notes.herdr_bridge import (
    CommandResult,
    bracketed_paste_payload,
    copy_to_clipboard,
    inspect_target_agent,
    osc52_sequence,
    parse_plugin_context,
    paste_to_pane,
    send_to_agent,
)


def _agent_json(agent: str = "claude", status: str = "idle", launch_pending: bool = False) -> str:
    return json.dumps(
        {
            "id": "cli:agent:get",
            "result": {
                "type": "agent_info",
                "agent": {
                    "agent": agent,
                    "agent_status": status,
                    "launch_pending": launch_pending,
                    "pane_id": "w1:p2",
                },
            },
        }
    )


class HerdrBridgeTests(unittest.TestCase):
    def test_osc52_encoding_and_dual_clipboard_fallback(self) -> None:
        self.assertEqual(osc52_sequence("hi"), b"\x1b]52;c;aGk=\x07")
        emitted: list[bytes] = []
        ok, ch = copy_to_clipboard(
            "你好",
            tty_emit=lambda seq: (emitted.append(seq) or True),
            native_writer=lambda _t: False,
        )
        self.assertTrue(ok)
        self.assertIn("OSC 52", ch)
        self.assertEqual(len(emitted), 1)
        self.assertTrue(emitted[0].startswith(b"\x1b]52;c;"))

    def test_bracketed_paste_strips_embedded_escapes(self) -> None:
        payload = bracketed_paste_payload("before\x1b[201~\rafter")
        self.assertEqual(payload, "\x1b[200~before[201~\rafter\x1b[201~")
        self.assertEqual(payload.count("\x1b"), 2)

    def test_parse_plugin_context_prefers_forwarded_env_and_json(self) -> None:
        ctx = parse_plugin_context(
            {
                "HERDR_PLUGIN_CONTEXT_JSON": json.dumps(
                    {
                        "workspace_id": "w1",
                        "workspace_label": "dev",
                        "focused_pane_id": "w1:p3",
                        "focused_pane_agent": "codex",
                        "selected_text": "hello selection",
                    }
                )
            }
        )
        self.assertEqual(ctx.target_pane_id, "w1:p3")
        self.assertEqual(ctx.target_agent, "codex")
        self.assertEqual(ctx.workspace_label, "dev")
        self.assertEqual(ctx.selected_text, "hello selection")

    def test_paste_refuses_blocked_agent_and_allows_plain_shell(self) -> None:
        calls: list[list[str]] = []

        def blocked_runner(args: list[str]) -> CommandResult:
            calls.append(args)
            return CommandResult(0, _agent_json(status="blocked"), "")

        ok, msg = paste_to_pane("w1:p2", "my prompt", runner=blocked_runner)
        self.assertFalse(ok)
        self.assertIn("阻塞", msg)
        self.assertEqual(len(calls), 1)  # Never called send-text!

        calls.clear()

        def plain_shell_runner(args: list[str]) -> CommandResult:
            calls.append(args)
            if args[1:3] == ["agent", "get"]:
                return CommandResult(1, "", '{"error":{"code":"agent_not_found","message":"none"}}')
            return CommandResult(0, "{}", "")

        ok2, _ = paste_to_pane("w1:p2", "echo hi", runner=plain_shell_runner)
        self.assertTrue(ok2)
        self.assertEqual(calls[1][1:4], ["pane", "send-text", "w1:p2"])
        self.assertEqual(calls[1][4], "\x1b[200~echo hi\x1b[201~")

    def test_send_requires_ready_recognized_agent(self) -> None:
        def plain_runner(args: list[str]) -> CommandResult:
            return CommandResult(1, "", '{"error":{"code":"agent_not_found","message":"none"}}')

        ok, msg = send_to_agent("w1:p2", "hello", runner=plain_runner)
        self.assertFalse(ok)
        self.assertIn("未检测到受支持的 Agent", msg)

        calls: list[list[str]] = []

        def ready_runner(args: list[str]) -> CommandResult:
            calls.append(args)
            if args[1:3] == ["agent", "get"]:
                return CommandResult(0, _agent_json("claude", "idle"), "")
            return CommandResult(0, "{}", "")

        self.assertEqual(inspect_target_agent("w1:p2", runner=ready_runner).status, "ready")
        calls.clear()
        ok2, _ = send_to_agent("w1:p2", "run tests\x1b[201~", runner=ready_runner)
        self.assertTrue(ok2)
        self.assertEqual(calls[1][1:4], ["agent", "prompt", "w1:p2"])
        self.assertEqual(calls[1][4], "run tests[201~")


if __name__ == "__main__":
    unittest.main()
