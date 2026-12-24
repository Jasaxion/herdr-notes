"""Raw POSIX PTY runner: termios, select.poll (POLLHUP-safe), VT/UTF-8/Mouse/Paste parser, and diff renderer."""

from __future__ import annotations

import fcntl
import os
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import tty
from typing import Callable

from .app import InputEvent, KeyEvent, MouseEvent, NotesApp, PasteEvent, RenderFrame
from .store import load_plugin_config

ENTER_TUI_SEQ = b"\x1b[?1049h\x1b[?2004h\x1b[?1000h\x1b[?1002h\x1b[?1006h\x1b[?25l"
LEAVE_TUI_SEQ = b"\x1b[?1006l\x1b[?1002l\x1b[?1000l\x1b[?2004l\x1b[?25h\x1b[0m\x1b[?1049l"
SYNC_START = b"\x1b[?2026h"
SYNC_END = b"\x1b[?2026l"
PASTE_START_BYTES = b"\x1b[200~"
PASTE_END_BYTES = b"\x1b[201~"

_SGR_MOUSE_RE = re.compile(rb"^\x1b\[<(\d+);(\d+);(\d+)([Mm])")
_SGR_MOUSE_PREFIX_RE = re.compile(rb"^\x1b\[<[\d;]*$")
_CSI_COMPLETE_RE = re.compile(rb"^\x1b\[([0-9;:?]*)([A-Za-z~])")
_CSI_PREFIX_RE = re.compile(rb"^\x1b\[[0-9;:?]*$")

_CSI_KEY_MAP: dict[tuple[bytes, bytes], str] = {
    (b"", b"A"): "up",
    (b"", b"B"): "down",
    (b"", b"C"): "right",
    (b"", b"D"): "left",
    (b"", b"H"): "home",
    (b"", b"F"): "end",
    (b"", b"Z"): "shift+tab",
    (b"1", b"~"): "home",
    (b"4", b"~"): "end",
    (b"7", b"~"): "home",
    (b"8", b"~"): "end",
    (b"3", b"~"): "delete",
    (b"5", b"~"): "pageup",
    (b"6", b"~"): "pagedown",
    # Modified arrows (Ctrl/Alt/Shift) fall back cleanly to navigation
    (b"1;5", b"A"): "up",
    (b"1;5", b"B"): "down",
    (b"1;5", b"C"): "right",
    (b"1;5", b"D"): "left",
    (b"1;3", b"A"): "up",
    (b"1;3", b"B"): "down",
    (b"1;3", b"C"): "right",
    (b"1;3", b"D"): "left",
    (b"1;2", b"A"): "shift+up",
    (b"1;2", b"B"): "shift+down",
    (b"1;2", b"C"): "shift+right",
    (b"1;2", b"D"): "shift+left",
    (b"1;2", b"H"): "shift+home",
    (b"1;2", b"F"): "shift+end",
}

_SS3_KEY_MAP: dict[int, str] = {
    ord("A"): "up",
    ord("B"): "down",
    ord("C"): "right",
    ord("D"): "left",
    ord("H"): "home",
    ord("F"): "end",
}


def _decode_modified_codepoint(
    key_cp: int,
    mod_val: int,
    shifted_cp: int | None = None,
    base_cp: int | None = None,
) -> InputEvent | None:
    bits = max(0, mod_val - 1)
    shift = bool(bits & 1)
    alt = bool(bits & 2)
    ctrl = bool(bits & 4)
    super_m = bool(bits & 8)

    if key_cp == 27:
        return KeyEvent("esc")
    if key_cp == 13:
        return KeyEvent("enter")
    if key_cp == 9:
        return KeyEvent("shift+tab" if shift else "tab")
    if key_cp in (127, 8):
        return KeyEvent("alt+backspace" if alt else "backspace")

    shortcut_cp = base_cp if (base_cp is not None and 32 <= base_cp < 127) else key_cp
    if super_m and 32 <= shortcut_cp < 127:
        ch = chr(shortcut_cp).lower()
        return KeyEvent(f"super+shift+{ch}" if shift else f"super+{ch}")
    if ctrl and 32 <= shortcut_cp < 127:
        ch = chr(shortcut_cp).lower()
        if ch == " ":
            return KeyEvent("ctrl+space")
        if "a" <= ch <= "z":
            return KeyEvent(f"ctrl+{ch}")
    if alt and 32 <= shortcut_cp < 127:
        return KeyEvent(f"alt+{chr(shortcut_cp).lower()}", text=chr(shortcut_cp))

    out_cp = shifted_cp if (shift and shifted_cp is not None and shifted_cp >= 32) else key_cp
    if 32 <= out_cp <= 0x10FFFF and not (0xD800 <= out_cp <= 0xDFFF):
        return KeyEvent("char", text=chr(out_cp))
    return None


def _decode_csi_u(params: bytes) -> InputEvent | None:
    """Decode Kitty Keyboard Protocol CSI-u (`ESC [ <cp>[:<shifted>[:<base>]][;<mod>[:<ev>]] u`)."""
    if not params:
        return None
    fields = params.split(b";")
    kparts = [p for p in fields[0].split(b":")]
    if not kparts or not kparts[0].isdigit():
        return None
    key_cp = int(kparts[0])
    shifted_cp = int(kparts[1]) if len(kparts) >= 2 and kparts[1].isdigit() else None
    base_cp = int(kparts[2]) if len(kparts) >= 3 and kparts[2].isdigit() else None

    mod_val = 1
    ev_type = 1
    if len(fields) >= 2 and fields[1]:
        mparts = fields[1].split(b":")
        if mparts[0].isdigit():
            mod_val = int(mparts[0])
        if len(mparts) >= 2 and mparts[1].isdigit():
            ev_type = int(mparts[1])

    # Ignore Kitty key-release events (:3)
    if ev_type == 3:
        return None
    return _decode_modified_codepoint(key_cp, mod_val, shifted_cp=shifted_cp, base_cp=base_cp)


def _decode_modify_other_keys(params: bytes) -> InputEvent | None:
    """Decode xterm modifyOtherKeys (`ESC [ 27 ; <mod> ; <cp> ~`)."""
    fields = params.split(b";")
    if len(fields) == 3 and fields[0] == b"27" and fields[1].isdigit() and fields[2].isdigit():
        return _decode_modified_codepoint(int(fields[2]), int(fields[1]))
    return None


def _utf8_char_len(lead: int) -> int:
    if lead < 0x80:
        return 1
    if (lead & 0xE0) == 0xC0:
        return 2
    if (lead & 0xF0) == 0xE0:
        return 3
    if (lead & 0xF8) == 0xF0:
        return 4
    return 1


class InputParser:
    """Incremental byte-stream parser for UTF-8, VT keys, Bracketed Paste, and SGR Mouse."""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.in_paste = False
        self.paste_buf = bytearray()
        self.paste_started = 0.0

    def feed(self, data: bytes) -> None:
        if data:
            self.buf.extend(data)

    def drain(self, poll_more: Callable[[int], bytes] | None = None) -> list[InputEvent]:
        events: list[InputEvent] = []

        def _more(ms: int) -> bool:
            if poll_more is None:
                return False
            chunk = poll_more(ms)
            if chunk:
                self.buf.extend(chunk)
                return True
            return False

        while self.buf or self.in_paste:
            if self.in_paste:
                end_pos = self.buf.find(PASTE_END_BYTES)
                if end_pos != -1:
                    self.paste_buf.extend(self.buf[:end_pos])
                    del self.buf[: end_pos + len(PASTE_END_BYTES)]
                    text = self.paste_buf.decode("utf-8", errors="replace")
                    self.paste_buf.clear()
                    self.in_paste = False
                    events.append(PasteEvent(text=text))
                    continue
                # Move safe prefix (excluding potential split PASTE_END tail) into paste_buf
                keep_tail = len(PASTE_END_BYTES) - 1
                if len(self.buf) > keep_tail:
                    self.paste_buf.extend(self.buf[:-keep_tail])
                    del self.buf[:-keep_tail]
                if _more(40):
                    continue
                # Safety timeout if terminal drops paste end sequence
                if (time.monotonic() - self.paste_started) > 0.5:
                    self.paste_buf.extend(self.buf)
                    self.buf.clear()
                    text = self.paste_buf.decode("utf-8", errors="replace")
                    self.paste_buf.clear()
                    self.in_paste = False
                    if text:
                        events.append(PasteEvent(text=text))
                break

            b0 = self.buf[0]

            # Escape sequences
            if b0 == 0x1B:
                if len(self.buf) == 1:
                    if not _more(25):
                        del self.buf[:1]
                        events.append(KeyEvent("esc"))
                        continue

                # Bracketed paste start
                if self.buf.startswith(PASTE_START_BYTES):
                    del self.buf[: len(PASTE_START_BYTES)]
                    self.in_paste = True
                    self.paste_buf.clear()
                    self.paste_started = time.monotonic()
                    continue
                if PASTE_START_BYTES.startswith(bytes(self.buf)):
                    if _more(20):
                        continue

                b1 = self.buf[1]

                # CSI sequences: ESC [
                if b1 == ord("["):
                    # SGR Mouse: ESC [ < b ; x ; y M/m
                    m_mouse = _SGR_MOUSE_RE.match(self.buf)
                    if m_mouse:
                        btn = int(m_mouse.group(1))
                        col = max(0, int(m_mouse.group(2)) - 1)
                        row = max(0, int(m_mouse.group(3)) - 1)
                        pressed = m_mouse.group(4) == b"M"
                        del self.buf[: m_mouse.end()]
                        events.append(MouseEvent(button=btn, col=col, row=row, pressed=pressed))
                        continue
                    if _SGR_MOUSE_PREFIX_RE.match(self.buf):
                        if _more(20):
                            continue
                        del self.buf[: len(self.buf)]
                        continue

                    m_csi = _CSI_COMPLETE_RE.match(self.buf)
                    if m_csi:
                        params = m_csi.group(1)
                        final = m_csi.group(2)
                        del self.buf[: m_csi.end()]
                        if final == b"u":
                            ev = _decode_csi_u(params)
                            if ev is not None:
                                events.append(ev)
                            continue
                        if final == b"~" and params.startswith(b"27;"):
                            ev = _decode_modify_other_keys(params)
                            if ev is not None:
                                events.append(ev)
                            continue
                        mapped = _CSI_KEY_MAP.get((params, final))
                        if mapped:
                            events.append(KeyEvent(mapped))
                        continue
                    if _CSI_PREFIX_RE.match(self.buf):
                        if _more(20):
                            continue
                        # Incomplete/unknown CSI: discard ESC [
                        del self.buf[:2]
                        continue

                # SS3 sequences: ESC O <key>
                if b1 == ord("O"):
                    if len(self.buf) < 3 and not _more(20):
                        del self.buf[:2]
                        continue
                    if len(self.buf) >= 3:
                        key_name = _SS3_KEY_MAP.get(self.buf[2])
                        del self.buf[:3]
                        if key_name:
                            events.append(KeyEvent(key_name))
                        continue

                # Alt + Backspace / Alt + printable ASCII
                if b1 in (0x7F, 0x08):
                    del self.buf[:2]
                    events.append(KeyEvent("alt+backspace"))
                    continue
                if 32 <= b1 < 127:
                    ch = chr(b1).lower()
                    del self.buf[:2]
                    events.append(KeyEvent(f"alt+{ch}", text=chr(b1)))
                    continue

                # Fallback bare Esc
                del self.buf[:1]
                events.append(KeyEvent("esc"))
                continue

            # Standard control keys
            if b0 == 0x00:
                del self.buf[:1]
                events.append(KeyEvent("ctrl+space"))
                continue
            if b0 in (0x0D, 0x0A):
                del self.buf[:1]
                # Swallow LF immediately following CR
                if b0 == 0x0D and self.buf and self.buf[0] == 0x0A:
                    del self.buf[:1]
                events.append(KeyEvent("enter"))
                continue
            if b0 == 0x09:
                del self.buf[:1]
                events.append(KeyEvent("tab"))
                continue
            if b0 in (0x7F, 0x08):
                del self.buf[:1]
                events.append(KeyEvent("backspace"))
                continue
            if 0x01 <= b0 <= 0x1A:
                del self.buf[:1]
                events.append(KeyEvent(f"ctrl+{chr(b0 + 96)}"))
                continue
            if b0 < 0x20:
                del self.buf[:1]
                continue

            # UTF-8 character (ASCII or multibyte CJK/emoji)
            need = _utf8_char_len(b0)
            if len(self.buf) < need:
                if not _more(15) or len(self.buf) < need:
                    # Wait for next read or consume invalid byte if timeout
                    if len(self.buf) < need:
                        raw = bytes(self.buf[:1])
                        del self.buf[:1]
                        events.append(KeyEvent("char", text=raw.decode("utf-8", errors="replace")))
                        continue
            raw = bytes(self.buf[:need])
            del self.buf[:need]
            ch = raw.decode("utf-8", errors="replace")
            if ch:
                events.append(KeyEvent("char", text=ch))

        return events


def _write_all(fd: int, data: bytes) -> bool:
    view = memoryview(data)
    written = 0
    while written < len(view):
        try:
            n = os.write(fd, view[written:])
            if n <= 0:
                return False
            written += n
        except InterruptedError:
            continue
        except OSError:
            return False
    return True


def get_terminal_size(fd: int) -> tuple[int, int]:
    """Return (cols, rows) for `fd` via TIOCGWINSZ."""
    try:
        packed = fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\x00" * 8)
        rows, cols = struct.unpack("HHHH", packed)[:2]
        if cols > 0 and rows > 0:
            return cols, rows
    except OSError:
        pass
    sz = shutil.get_terminal_size(fallback=(100, 30))
    return sz.columns, sz.lines


def _resolve_editor_string(val: str, path_env: str | None = None) -> list[str] | None:
    parts = shlex.split(val)
    if not parts:
        return None
    exe = os.path.expanduser(parts[0])
    if os.path.sep in exe:
        if os.path.isfile(exe) and os.access(exe, os.X_OK):
            return [exe, *parts[1:]]
        return None
    found = shutil.which(exe, path=path_env)
    if found:
        return [found, *parts[1:]]
    return None


def resolve_external_editor(env: dict[str, str] | None = None) -> list[str] | None:
    """Resolve user's preferred external editor: env -> config.json -> VISUAL/EDITOR -> hx/nvim/vim/nano."""
    e = env if env is not None else os.environ
    path_env = e.get("PATH") if env is not None else None

    # 1. Explicit plugin env override
    explicit = (e.get("HERDR_NOTES_EDITOR") or "").strip()
    if explicit:
        resolved = _resolve_editor_string(explicit, path_env=path_env)
        if resolved:
            return resolved

    # 2. Plugin config.json `"editor": "hx"`
    cfg = load_plugin_config(e)
    cfg_editor = cfg.get("editor")
    if isinstance(cfg_editor, str) and cfg_editor.strip():
        resolved = _resolve_editor_string(cfg_editor.strip(), path_env=path_env)
        if resolved:
            return resolved

    # 3. Standard shell VISUAL / EDITOR
    for env_key in ("VISUAL", "EDITOR"):
        val = (e.get(env_key) or "").strip()
        if val:
            resolved = _resolve_editor_string(val, path_env=path_env)
            if resolved:
                return resolved

    # 4. Built-in fallback probe (prefers hx / helix if installed)
    for fallback in ("hx", "helix", "nvim", "vim", "vi", "nano"):
        found = shutil.which(fallback, path=path_env)
        if found:
            return [found]
    return None


def external_editor_label(env: dict[str, str] | None = None) -> str:
    """Return concise human-friendly editor name for footer/help display."""
    cmd = resolve_external_editor(env)
    if not cmd:
        return "编辑器"
    base = os.path.basename(cmd[0]).lower()
    mapping = {
        "hx": "Helix",
        "helix": "Helix",
        "nvim": "Nvim",
        "vim": "Vim",
        "vi": "Vi",
        "nano": "Nano",
        "micro": "Micro",
        "emacs": "Emacs",
    }
    return mapping.get(base, base.capitalize())


def _run_external_editor(note_id: str, body: str) -> tuple[str, bool, str]:
    """Launch configured external editor on a temporary `.md` file containing `body`."""
    editor_cmd = resolve_external_editor()
    if not editor_cmd:
        return body, False, "未找到可用的外部编辑器（可在 config.json 配置 editor 或安装 hx/vim）"

    fd, tmp_path = tempfile.mkstemp(prefix=f"herdr-note-{note_id}-", suffix=".md")
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(body)
        proc = subprocess.run([*editor_cmd, tmp_path], check=False)
        if proc.returncode != 0:
            return body, False, f"编辑器异常退出 (code={proc.returncode})"
        with open(tmp_path, "r", encoding="utf-8", errors="replace") as fh:
            new_body = fh.read()
        return new_body, (new_body != body), ""
    except OSError as exc:
        return body, False, f"启动外部编辑器失败: {exc}"
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def render_diff_bytes(
    frame: RenderFrame,
    prev_lines: list[str],
    force_full: bool = False,
) -> bytes:
    """Build synchronized-output ANSI delta bytes from `prev_lines` to `frame`."""
    chunks: list[bytes] = [SYNC_START, b"\x1b[?25l"]
    if force_full or len(prev_lines) != len(frame.lines):
        chunks.append(b"\x1b[2J")
        for i, line in enumerate(frame.lines):
            chunks.append(f"\x1b[{i + 1};1H{line}\x1b[0m\x1b[K".encode("utf-8"))
    else:
        for i, line in enumerate(frame.lines):
            if line != prev_lines[i]:
                chunks.append(f"\x1b[{i + 1};1H{line}\x1b[0m\x1b[K".encode("utf-8"))

    if frame.cursor_visible:
        chunks.append(f"\x1b[{frame.cursor_row};{frame.cursor_col}H\x1b[?25h".encode("ascii"))
    chunks.append(SYNC_END)
    return b"".join(chunks)


def run_app(app: NotesApp) -> int:
    """Attach `NotesApp` to the interactive terminal PTY and run until quit or hangup."""
    owned_tty_fd: int | None = None
    if os.isatty(sys.stdin.fileno()) and os.isatty(sys.stdout.fileno()):
        in_fd = sys.stdin.fileno()
        out_fd = sys.stdout.fileno()
    else:
        try:
            owned_tty_fd = os.open("/dev/tty", os.O_RDWR)
            in_fd = owned_tty_fd
            out_fd = owned_tty_fd
        except OSError:
            sys.stderr.write("herdr-notes ui requires an interactive terminal (TTY).\n")
            return 1

    # Wire OSC 52 emitter straight to the active TTY fd
    app.tty_emit = lambda seq: _write_all(out_fd, seq)

    orig_termios = termios.tcgetattr(in_fd)
    resized = False
    terminated = False

    def _on_winch(_signum: int, _frame: object) -> None:
        nonlocal resized
        resized = True

    def _on_term(_signum: int, _frame: object) -> None:
        nonlocal terminated
        terminated = True

    prev_winch = signal.signal(signal.SIGWINCH, _on_winch)
    prev_term = signal.signal(signal.SIGTERM, _on_term)
    prev_hup = signal.signal(signal.SIGHUP, _on_term)

    def _enter_tui() -> None:
        tty.setraw(in_fd)
        _write_all(out_fd, ENTER_TUI_SEQ)

    def _leave_tui() -> None:
        _write_all(out_fd, LEAVE_TUI_SEQ)
        try:
            termios.tcsetattr(in_fd, termios.TCSADRAIN, orig_termios)
        except termios.error:
            pass

    poller = select.poll()
    poller.register(in_fd, select.POLLIN | select.POLLHUP | select.POLLERR | select.POLLNVAL)
    parser = InputParser()

    def _poll_more(timeout_ms: int) -> bytes:
        try:
            ready = poller.poll(timeout_ms)
        except InterruptedError:
            return b""
        for _, mask in ready:
            if mask & (select.POLLHUP | select.POLLERR | select.POLLNVAL):
                return b""
            if mask & select.POLLIN:
                try:
                    return os.read(in_fd, 4096)
                except OSError:
                    return b""
        return b""

    prev_lines: list[str] = []
    prev_size = (0, 0)
    force_full = True

    try:
        _enter_tui()

        while not app.quit and not terminated:
            # Handle requested external $EDITOR handoff
            if app.pending_external_edit:
                nid = app.pending_external_edit
                note = app.store.get(nid)
                if note is not None:
                    _leave_tui()
                    new_body, changed, err = _run_external_editor(nid, note.body)
                    _enter_tui()
                    if err:
                        app.pending_external_edit = None
                        app._set_status(err, "err")
                    else:
                        app.apply_external_editor_result(nid, new_body, changed)
                    prev_lines = []
                    force_full = True
                else:
                    app.pending_external_edit = None

            cols, rows = get_terminal_size(out_fd)
            if resized or (cols, rows) != prev_size:
                resized = False
                prev_size = (cols, rows)
                force_full = True

            frame = app.render(cols, rows)
            payload = render_diff_bytes(frame, prev_lines, force_full=force_full)
            if not _write_all(out_fd, payload):
                break
            prev_lines = frame.lines
            force_full = False

            timeout_ms = 50 if (app.mode == "edit" and app.editor.dirty) else 200
            try:
                ready = poller.poll(timeout_ms)
            except InterruptedError:
                continue

            if not ready:
                app.tick()
                continue

            hung_up = False
            for _, mask in ready:
                if mask & (select.POLLHUP | select.POLLERR | select.POLLNVAL):
                    hung_up = True
                    break
                if mask & select.POLLIN:
                    try:
                        chunk = os.read(in_fd, 4096)
                    except OSError:
                        hung_up = True
                        break
                    if not chunk:
                        # EOF on PTY controller close -> never spin!
                        hung_up = True
                        break
                    parser.feed(chunk)
                    for ev in parser.drain(_poll_more):
                        app.handle_event(ev)
                        if app.quit or app.pending_external_edit:
                            break
            if hung_up:
                break
            app.tick()

        app.shutdown_flush()
        return 0
    finally:
        _leave_tui()
        signal.signal(signal.SIGWINCH, prev_winch)
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGHUP, prev_hup)
        if owned_tty_fd is not None:
            try:
                os.close(owned_tty_fd)
            except OSError:
                pass
