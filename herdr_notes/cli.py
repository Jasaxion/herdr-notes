"""CLI subcommand dispatcher for Herdr plugin actions (`open`, `new`, `capture`) and popup `ui`."""

from __future__ import annotations

import os
from pathlib import Path
import sys

from . import __version__
from .app import NotesApp
from .herdr_bridge import (
    notify,
    open_popup,
    parse_plugin_context,
    read_clipboard,
)
from .store import NoteStore, resolve_notes_dir
from .term import external_editor_label, run_app

USAGE = """herdr-notes — Lightweight TUI scratchpad & prompt manager for Herdr

Usage:
  herdr-notes open      Open the Notes popup in Herdr
  herdr-notes new       Open the Notes popup and start a new note
  herdr-notes capture   Save terminal selection or clipboard as a new note
  herdr-notes ui        Run the interactive Notes TUI in the current terminal
  herdr-notes --version Print version
"""


def _plugin_root() -> str:
    env_root = (os.environ.get("HERDR_PLUGIN_ROOT") or "").strip()
    if env_root:
        return env_root
    return str(Path(__file__).resolve().parent.parent)


def _cmd_open(mode: str) -> int:
    ctx = parse_plugin_context()
    ok, err = open_popup(plugin_root=_plugin_root(), mode=mode, ctx=ctx)
    if not ok:
        notify("Herdr Notes 打开失败", err)
        sys.stderr.write(f"herdr-notes: {err}\n")
        return 1
    return 0


def _cmd_capture() -> int:
    ctx = parse_plugin_context()
    text = ctx.selected_text
    if not text:
        clip = read_clipboard()
        if clip and clip.strip():
            text = clip
    if not text or not text.strip():
        notify("无可保存文本", "请先在终端选中文本（或复制到剪贴板）后再使用 capture。")
        return 0

    store = NoteStore(resolve_notes_dir(), seed_if_empty=False)
    note = store.create_note(body=text.strip() + "\n", folder="", pinned=False, persist=True)
    ok, err = open_popup(plugin_root=_plugin_root(), mode="open", initial_note_id=note.id, ctx=ctx)
    if not ok:
        notify("已保存到备忘录，但弹窗打开失败", err)
        sys.stderr.write(f"herdr-notes: {err}\n")
        return 1
    return 0


def _cmd_ui() -> int:
    ctx = parse_plugin_context()
    mode = (os.environ.get("HERDR_NOTES_MODE") or "open").strip() or "open"
    initial_id = (os.environ.get("HERDR_NOTES_INITIAL_ID") or "").strip()
    store = NoteStore(resolve_notes_dir(), seed_if_empty=True)
    app = NotesApp(
        store=store,
        context=ctx,
        initial_mode=mode,
        initial_note_id=initial_id,
        editor_label=external_editor_label(),
    )
    return run_app(app)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return _cmd_ui()

    cmd = args[0]
    if cmd in ("-h", "--help", "help"):
        sys.stdout.write(USAGE)
        return 0
    if cmd in ("-V", "--version"):
        sys.stdout.write(f"herdr-notes {__version__}\n")
        return 0
    if cmd == "open":
        return _cmd_open("open")
    if cmd == "new":
        return _cmd_open("new")
    if cmd == "capture":
        return _cmd_capture()
    if cmd == "ui":
        return _cmd_ui()

    sys.stderr.write(f"Unknown command: {cmd}\n\n{USAGE}")
    return 2
