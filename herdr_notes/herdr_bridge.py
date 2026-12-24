"""Herdr CLI integration, invocation context parsing, OSC 52 + native clipboard, and Agent delivery."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import os
import platform
import subprocess
from typing import Callable, Literal

PASTE_START = "\x1b[200~"
PASTE_END = "\x1b[201~"


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[list[str]], CommandResult]


@dataclass(frozen=True)
class PluginContext:
    """Underlying Herdr pane/workspace metadata forwarded into the popup."""

    target_pane_id: str = ""
    target_agent: str = ""
    workspace_id: str = ""
    workspace_label: str = ""
    focused_pane_cwd: str = ""
    selected_text: str = ""


@dataclass(frozen=True)
class AgentCheck:
    """Result of inspecting a target pane via `herdr agent get`."""

    status: Literal["ready", "blocked", "pending", "plain_pane", "missing_pane", "error"]
    agent_kind: str = ""
    agent_name: str = ""
    message: str = ""


def herdr_bin(env: dict[str, str] | None = None) -> str:
    e = env if env is not None else os.environ
    return (e.get("HERDR_BIN_PATH") or "").strip() or "herdr"


def default_runner(args: list[str], timeout: float = 8.0) -> CommandResult:
    try:
        proc = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)
    except FileNotFoundError:
        return CommandResult(127, "", f"command not found: {args[0]}")
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", f"command timed out: {' '.join(args[:2])}")
    except OSError as exc:
        return CommandResult(1, "", str(exc))


def parse_plugin_context(env: dict[str, str] | None = None) -> PluginContext:
    """Extract target pane, agent, workspace, and selection from Herdr env vars."""
    e = env if env is not None else os.environ
    decoded: dict[str, object] = {}
    raw_json = (e.get("HERDR_PLUGIN_CONTEXT_JSON") or "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                decoded = parsed
        except json.JSONDecodeError:
            pass

    def _s(key: str) -> str:
        val = decoded.get(key)
        return val.strip() if isinstance(val, str) else ""

    target_pane = (
        (e.get("HERDR_NOTES_TARGET_PANE") or "").strip()
        or _s("focused_pane_id")
        or (e.get("HERDR_ACTIVE_PANE_ID") or "").strip()
        or (e.get("HERDR_PANE_ID") or "").strip()
    )
    target_agent = (
        (e.get("HERDR_NOTES_TARGET_AGENT") or "").strip()
        or _s("focused_pane_agent")
    )
    workspace_id = _s("workspace_id") or (e.get("HERDR_WORKSPACE_ID") or "").strip()
    workspace_label = (
        (e.get("HERDR_NOTES_WORKSPACE") or "").strip()
        or _s("workspace_label")
        or workspace_id
    )
    cwd = _s("focused_pane_cwd") or (e.get("HERDR_ACTIVE_PANE_CWD") or "").strip()
    selected = decoded.get("selected_text")
    selected_text = selected if isinstance(selected, str) and selected.strip() else ""

    return PluginContext(
        target_pane_id=target_pane,
        target_agent=target_agent,
        workspace_id=workspace_id,
        workspace_label=workspace_label,
        focused_pane_cwd=cwd,
        selected_text=selected_text,
    )


def osc52_sequence(text: str) -> bytes:
    """Build an OSC 52 escape sequence for setting the viewing terminal's clipboard."""
    encoded = base64.b64encode(text.encode("utf-8"))
    return b"\x1b]52;c;" + encoded + b"\x07"


def _native_clipboard_writers() -> list[list[str]]:
    if platform.system() == "Darwin":
        return [["pbcopy"]]
    return [
        ["wl-copy"],
        ["xclip", "-selection", "clipboard", "-in"],
        ["xsel", "--clipboard", "--input"],
    ]


def _native_clipboard_readers() -> list[list[str]]:
    if platform.system() == "Darwin":
        return [["pbpaste"]]
    return [
        ["wl-paste", "--no-newline"],
        ["xclip", "-selection", "clipboard", "-out"],
        ["xsel", "--clipboard", "--output"],
    ]


def write_native_clipboard(text: str) -> bool:
    """Best-effort write to local OS clipboard."""
    payload = text.encode("utf-8")
    for cmd in _native_clipboard_writers():
        try:
            proc = subprocess.run(
                cmd,
                input=payload,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0:
                return True
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
    return False


def read_clipboard() -> str | None:
    """Best-effort read from local OS clipboard."""
    for cmd in _native_clipboard_readers():
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0:
                return proc.stdout.decode("utf-8", errors="replace")
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
    return None


def copy_to_clipboard(
    text: str,
    tty_emit: Callable[[bytes], bool] | None = None,
    native_writer: Callable[[str], bool] = write_native_clipboard,
) -> tuple[bool, str]:
    """Dual-write clipboard via native OS tool AND OSC 52 terminal sequence.

    Succeeds if either destination succeeded (remote SSH servers often lack xclip/wl-copy
    while Herdr 0.9.0+ forwards OSC 52 straight to the local viewing client).
    """
    native_ok = native_writer(text)
    osc_ok = tty_emit(osc52_sequence(text)) if tty_emit is not None else False
    if native_ok and osc_ok:
        return True, "系统剪贴板 + OSC 52"
    if osc_ok:
        return True, "OSC 52 终端剪贴板"
    if native_ok:
        return True, "系统剪贴板"
    return False, "未找到可用的剪贴板工具（且终端未响应 OSC 52）"


def without_escapes(text: str) -> str:
    """Strip ESC bytes so untrusted text cannot terminate bracketed paste early."""
    return text.replace("\x1b", "")


def bracketed_paste_payload(text: str) -> str:
    """Wrap sanitized text in terminal bracketed-paste markers."""
    return f"{PASTE_START}{without_escapes(text)}{PASTE_END}"


def _parse_herdr_error(stderr: str) -> tuple[str | None, str]:
    trimmed = stderr.strip()
    if not trimmed:
        return None, ""
    try:
        obj = json.loads(trimmed)
        if isinstance(obj, dict) and isinstance(obj.get("error"), dict):
            err = obj["error"]
            code = err.get("code") if isinstance(err.get("code"), str) else None
            msg = err.get("message") if isinstance(err.get("message"), str) else trimmed
            return code, msg
    except json.JSONDecodeError:
        pass
    return None, trimmed


def inspect_target_agent(
    pane_id: str,
    runner: CommandRunner = default_runner,
    env: dict[str, str] | None = None,
) -> AgentCheck:
    """Inspect whether `pane_id` hosts a ready coding agent, blocked agent, or plain shell."""
    if not pane_id:
        return AgentCheck("missing_pane", message="未检测到目标面板（请通过 Herdr 快捷键打开）")

    res = runner([herdr_bin(env), "agent", "get", pane_id])
    if res.returncode != 0:
        code, msg = _parse_herdr_error(res.stderr)
        if code == "agent_not_found":
            return AgentCheck("plain_pane", message="目标面板未运行受支持的 Agent")
        if code == "pane_not_found":
            return AgentCheck("missing_pane", message=f"目标面板 {pane_id} 已关闭")
        if code == "agent_blocked":
            return AgentCheck("blocked", message="目标 Agent 正在等待审批/确认")
        if code == "agent_not_ready":
            return AgentCheck("pending", message="目标 Agent 尚未就绪")
        return AgentCheck("error", message=msg or "查询目标面板失败")

    try:
        parsed = json.loads(res.stdout)
    except json.JSONDecodeError:
        return AgentCheck("error", message="Herdr 返回了无法解析的状态信息")

    agent = parsed.get("result", {}).get("agent") if isinstance(parsed, dict) else None
    if not isinstance(agent, dict):
        return AgentCheck("plain_pane", message="目标面板未运行受支持的 Agent")

    kind = agent.get("agent") if isinstance(agent.get("agent"), str) else ""
    name = agent.get("name") if isinstance(agent.get("name"), str) else ""
    status = agent.get("agent_status") if isinstance(agent.get("agent_status"), str) else ""
    launch_pending = bool(agent.get("launch_pending", False))

    if status == "blocked":
        return AgentCheck("blocked", agent_kind=kind, agent_name=name, message="目标 Agent 正在等待审批确认")
    if not kind:
        return AgentCheck("plain_pane", agent_name=name, message="目标面板当前为普通终端")
    if launch_pending:
        return AgentCheck("pending", agent_kind=kind, agent_name=name, message="目标 Agent 正在启动中")
    return AgentCheck("ready", agent_kind=kind, agent_name=name)


def paste_to_pane(
    pane_id: str,
    text: str,
    runner: CommandRunner = default_runner,
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Paste `text` into `pane_id` without pressing Enter, guarding against blocked agents."""
    if not text.strip():
        return False, "当前内容为空，无可填入文本"
    check = inspect_target_agent(pane_id, runner=runner, env=env)
    if check.status == "blocked":
        return False, "⚠ 目标 Agent 正处于审批/提问阻塞状态，已取消填入以免误触"
    if check.status == "pending":
        return False, "⚠ 目标 Agent 正在启动中，请稍后再试"
    if check.status == "missing_pane":
        return False, f"⚠ {check.message}"
    if check.status == "error":
        return False, f"⚠ {check.message}"

    res = runner([herdr_bin(env), "pane", "send-text", pane_id, bracketed_paste_payload(text)])
    if res.returncode != 0:
        _, msg = _parse_herdr_error(res.stderr)
        return False, f"填入失败: {msg or 'herdr pane send-text 出错'}"
    target_label = check.agent_name or check.agent_kind or pane_id
    return True, f"✓ 已填入目标面板 ({target_label})"


def send_to_agent(
    pane_id: str,
    text: str,
    runner: CommandRunner = default_runner,
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Submit `text` directly as a prompt to a recognized, ready Agent in `pane_id`."""
    if not text.strip():
        return False, "当前内容为空，无可发送文本"
    check = inspect_target_agent(pane_id, runner=runner, env=env)
    if check.status == "blocked":
        return False, "⚠ 目标 Agent 正处于审批/提问阻塞状态，未发送"
    if check.status == "pending":
        return False, "⚠ 目标 Agent 正在启动中，请稍后再试"
    if check.status == "plain_pane":
        return False, "⚠ 目标面板未检测到受支持的 Agent（可改按 p 仅填入输入框，或按 y 复制）"
    if check.status != "ready":
        return False, f"⚠ {check.message}"

    res = runner([herdr_bin(env), "agent", "prompt", pane_id, without_escapes(text)])
    if res.returncode != 0:
        code, msg = _parse_herdr_error(res.stderr)
        if code == "agent_blocked":
            return False, "⚠ 目标 Agent 正处于审批/提问阻塞状态，未发送"
        return False, f"发送失败: {msg or 'herdr agent prompt 出错'}"
    target_label = check.agent_name or check.agent_kind or pane_id
    return True, f"✓ 已发送给 Agent ({target_label})"


def notify(
    title: str,
    body: str | None = None,
    runner: CommandRunner = default_runner,
    env: dict[str, str] | None = None,
) -> None:
    """Best-effort Herdr toast notification."""
    args = [herdr_bin(env), "notification", "show", title]
    if body:
        args.extend(["--body", body])
    runner(args)


def open_popup(
    plugin_root: str,
    mode: str = "open",
    initial_note_id: str = "",
    ctx: PluginContext | None = None,
    runner: CommandRunner = default_runner,
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Ask Herdr server to open the `notes` popup pane with forwarded context."""
    context = ctx or parse_plugin_context(env)
    args = [
        herdr_bin(env),
        "plugin",
        "pane",
        "open",
        "--cwd",
        plugin_root,
        "--plugin",
        "notes",
        "--entrypoint",
        "popup",
        "--placement",
        "popup",
        "--env",
        f"HERDR_NOTES_MODE={mode}",
        "--focus",
    ]
    if initial_note_id:
        args.extend(["--env", f"HERDR_NOTES_INITIAL_ID={initial_note_id}"])
    if context.target_pane_id:
        args.extend(["--env", f"HERDR_NOTES_TARGET_PANE={context.target_pane_id}"])
    if context.target_agent:
        args.extend(["--env", f"HERDR_NOTES_TARGET_AGENT={context.target_agent}"])
    if context.workspace_label:
        args.extend(["--env", f"HERDR_NOTES_WORKSPACE={context.workspace_label}"])

    res = runner(args)
    if res.returncode != 0:
        _, msg = _parse_herdr_error(res.stderr)
        return False, msg or "无法打开 Herdr Notes 弹窗"
    return True, ""
