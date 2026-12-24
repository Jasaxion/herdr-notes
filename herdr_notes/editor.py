"""Multiline UTF-8/CJK text editor buffer with smart list continuation, Undo/Redo, and soft-wrap navigation."""

from __future__ import annotations

import re
import time

from .width import WrappedLayout, wrap_lines_with_cursor

_TODO_PREFIX_RE = re.compile(r"^(\s*[-*]\s*)\[[ xX]\]\s+(.*)$")
_BULLET_PREFIX_RE = re.compile(r"^(\s*[-*+]\s+)(.*)$")
_ORDERED_PREFIX_RE = re.compile(r"^(\s*)(\d+)\.\s+(.*)$")
_INDENT_RE = re.compile(r"^([ \t]+)\S")

MAX_UNDO_DEPTH = 100
UNDO_COALESCE_SECONDS = 0.8


class TextEditor:
    """Pure, TTY-independent multiline text buffer."""

    def __init__(self, text: str = "") -> None:
        self.text: str = text.replace("\r\n", "\n").replace("\r", "\n")
        self.cursor: int = len(self.text)
        self.anchor: int | None = None
        self.preferred_vcol: int | None = None
        self.scroll_top: int = 0
        self.dirty: bool = False
        self.last_edit_ts: float = 0.0
        self._undo_stack: list[tuple[str, int]] = []
        self._redo_stack: list[tuple[str, int]] = []
        self._last_op_kind: str = ""
        self._last_op_ts: float = 0.0

    def load(self, text: str, cursor_end: bool = True) -> None:
        """Replace buffer contents cleanly (resetting undo/dirty/selection flags)."""
        self.text = text.replace("\r\n", "\n").replace("\r", "\n")
        self.cursor = len(self.text) if cursor_end else 0
        self.anchor = None
        self.preferred_vcol = None
        self.scroll_top = 0
        self.dirty = False
        self.last_edit_ts = 0.0
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._last_op_kind = ""
        self._last_op_ts = 0.0

    # --- Selection Helpers ---

    def has_selection(self) -> bool:
        return self.anchor is not None and self.anchor != self.cursor

    def selection_range(self) -> tuple[int, int] | None:
        if not self.has_selection():
            return None
        assert self.anchor is not None
        return (min(self.anchor, self.cursor), max(self.anchor, self.cursor))

    def selected_text(self) -> str:
        rng = self.selection_range()
        return self.text[rng[0] : rng[1]] if rng else ""

    def clear_selection(self) -> None:
        self.anchor = None

    def toggle_mark(self) -> bool:
        if self.anchor is None:
            self.anchor = self.cursor
            return True
        self.anchor = None
        return False

    def select_all(self) -> bool:
        if not self.text:
            return False
        self.anchor = 0
        self.cursor = len(self.text)
        self.preferred_vcol = None
        return True

    def delete_selection(self) -> bool:
        rng = self.selection_range()
        if rng is None:
            self.anchor = None
            return False
        s0, s1 = rng
        self._push_undo("delete_sel", force=True)
        self.text = self.text[:s0] + self.text[s1:]
        self.cursor = s0
        self.anchor = None
        self._touch()
        return True

    def mark_saved(self) -> None:
        self.dirty = False

    def _push_undo(self, op_kind: str, force: bool = False) -> None:
        now = time.monotonic()
        coalesce = (
            not force
            and op_kind == self._last_op_kind
            and op_kind in ("type", "backspace")
            and (now - self._last_op_ts) < UNDO_COALESCE_SECONDS
            and bool(self._undo_stack)
        )
        if not coalesce:
            self._undo_stack.append((self.text, self.cursor))
            if len(self._undo_stack) > MAX_UNDO_DEPTH:
                self._undo_stack.pop(0)
        self._redo_stack.clear()
        self._last_op_kind = op_kind
        self._last_op_ts = now

    def _touch(self) -> None:
        self.dirty = True
        self.last_edit_ts = time.monotonic()
        self.preferred_vcol = None

    def _line_bounds(self) -> tuple[int, int]:
        start = self.text.rfind("\n", 0, self.cursor) + 1
        end = self.text.find("\n", self.cursor)
        if end == -1:
            end = len(self.text)
        return start, end

    def insert_char(self, ch: str) -> None:
        """Insert one printable character (or multi-char IME commit), replacing selection if active."""
        if not ch:
            return
        if ch in ("\r", "\n"):
            self.newline_smart()
            return
        rng = self.selection_range()
        if rng is not None:
            s0, s1 = rng
            self._push_undo("replace_sel", force=True)
            self.text = self.text[:s0] + ch + self.text[s1:]
            self.cursor = s0 + len(ch)
            self.anchor = None
            self._touch()
            return
        self.anchor = None
        force = ch.isspace()
        self._push_undo("type", force=force)
        self.text = self.text[: self.cursor] + ch + self.text[self.cursor :]
        self.cursor += len(ch)
        self._touch()

    def insert_paste(self, pasted: str) -> None:
        """Atomically insert multi-line bracketed paste without smart-list side effects."""
        if not pasted:
            return
        normalized = pasted.replace("\r\n", "\n").replace("\r", "\n")
        self._push_undo("paste", force=True)
        rng = self.selection_range()
        if rng is not None:
            s0, s1 = rng
            self.text = self.text[:s0] + normalized + self.text[s1:]
            self.cursor = s0 + len(normalized)
        else:
            self.text = self.text[: self.cursor] + normalized + self.text[self.cursor :]
            self.cursor += len(normalized)
        self.anchor = None
        self._touch()

    def newline_smart(self) -> None:
        """Insert newline with smart Markdown Todo/bullet/numbered list continuation."""
        self._push_undo("newline", force=True)
        rng = self.selection_range()
        if rng is not None:
            s0, s1 = rng
            self.text = self.text[:s0] + self.text[s1:]
            self.cursor = s0
        self.anchor = None
        ls, le = self._line_bounds()
        before = self.text[ls : self.cursor]
        after = self.text[self.cursor : le]

        m_todo = _TODO_PREFIX_RE.match(before)
        if m_todo:
            if not m_todo.group(2).strip() and not after.strip():
                self.text = self.text[:ls] + self.text[self.cursor :]
                self.cursor = ls
                self._touch()
                return
            ins = f"\n{m_todo.group(1)}[ ] "
            self.text = self.text[: self.cursor] + ins + self.text[self.cursor :]
            self.cursor += len(ins)
            self._touch()
            return

        m_bullet = _BULLET_PREFIX_RE.match(before)
        if m_bullet:
            if not m_bullet.group(2).strip() and not after.strip():
                self.text = self.text[:ls] + self.text[self.cursor :]
                self.cursor = ls
                self._touch()
                return
            ins = f"\n{m_bullet.group(1)}"
            self.text = self.text[: self.cursor] + ins + self.text[self.cursor :]
            self.cursor += len(ins)
            self._touch()
            return

        m_ord = _ORDERED_PREFIX_RE.match(before)
        if m_ord:
            if not m_ord.group(3).strip() and not after.strip():
                self.text = self.text[:ls] + self.text[self.cursor :]
                self.cursor = ls
                self._touch()
                return
            next_num = int(m_ord.group(2)) + 1
            ins = f"\n{m_ord.group(1)}{next_num}. "
            self.text = self.text[: self.cursor] + ins + self.text[self.cursor :]
            self.cursor += len(ins)
            self._touch()
            return

        m_indent = _INDENT_RE.match(before)
        ins = f"\n{m_indent.group(1)}" if m_indent else "\n"
        self.text = self.text[: self.cursor] + ins + self.text[self.cursor :]
        self.cursor += len(ins)
        self._touch()

    def indent(self) -> None:
        """Insert two-space indentation at line start (if in leading ws) or at cursor."""
        self.anchor = None
        self._push_undo("indent", force=True)
        ls, _ = self._line_bounds()
        if self.text[ls : self.cursor].strip() == "":
            self.text = self.text[:ls] + "  " + self.text[ls:]
            self.cursor += 2
        else:
            self.text = self.text[: self.cursor] + "  " + self.text[self.cursor :]
            self.cursor += 2
        self._touch()

    def unindent(self) -> None:
        """Remove up to 2 leading spaces (or 1 leading tab) from current logical line."""
        self.anchor = None
        ls, _ = self._line_bounds()
        remove = 0
        if self.text[ls : ls + 2] == "  ":
            remove = 2
        elif self.text[ls : ls + 1] in (" ", "\t"):
            remove = 1
        if remove == 0:
            return
        self._push_undo("unindent", force=True)
        self.text = self.text[:ls] + self.text[ls + remove :]
        self.cursor = max(ls, self.cursor - remove)
        self._touch()

    def backspace(self) -> None:
        if self.delete_selection():
            return
        if self.cursor <= 0:
            return
        prev_ch = self.text[self.cursor - 1]
        self._push_undo("backspace", force=(prev_ch == "\n"))
        self.text = self.text[: self.cursor - 1] + self.text[self.cursor :]
        self.cursor -= 1
        self._touch()

    def delete_forward(self) -> None:
        if self.delete_selection():
            return
        if self.cursor >= len(self.text):
            return
        self._push_undo("delete", force=True)
        self.text = self.text[: self.cursor] + self.text[self.cursor + 1 :]
        self._touch()

    def delete_word_back(self) -> None:
        """Delete previous word (Ctrl+W / Alt+Backspace), handling ASCII and CJK cleanly."""
        if self.delete_selection():
            return
        if self.cursor <= 0:
            return
        self._push_undo("kill", force=True)
        pos = self.cursor
        # Stop at newline boundary if not directly after a newline
        if self.text[pos - 1] == "\n":
            pos -= 1
        else:
            while pos > 0 and self.text[pos - 1] in (" ", "\t"):
                pos -= 1
            if pos > 0 and self.text[pos - 1] != "\n":
                ch_is_word = self.text[pos - 1].isalnum() or self.text[pos - 1] == "_"
                while pos > 0 and self.text[pos - 1] not in (" ", "\t", "\n"):
                    cur_is_word = self.text[pos - 1].isalnum() or self.text[pos - 1] == "_"
                    if cur_is_word != ch_is_word:
                        break
                    pos -= 1
        self.text = self.text[:pos] + self.text[self.cursor :]
        self.cursor = pos
        self._touch()

    def kill_to_line_start(self) -> None:
        """Delete from logical line start to cursor (Ctrl+U)."""
        self.anchor = None
        ls, _ = self._line_bounds()
        if self.cursor <= ls:
            return
        self._push_undo("kill", force=True)
        self.text = self.text[:ls] + self.text[self.cursor :]
        self.cursor = ls
        self._touch()

    def kill_to_line_end(self) -> None:
        """Delete from cursor to logical line end, or join next line if at EOL (Ctrl+K)."""
        self.anchor = None
        if self.cursor >= len(self.text):
            return
        _, le = self._line_bounds()
        self._push_undo("kill", force=True)
        if self.cursor == le and le < len(self.text) and self.text[le] == "\n":
            self.text = self.text[:le] + self.text[le + 1 :]
        else:
            self.text = self.text[: self.cursor] + self.text[le:]
        self._touch()

    def undo(self) -> bool:
        if not self._undo_stack:
            return False
        self._redo_stack.append((self.text, self.cursor))
        self.text, self.cursor = self._undo_stack.pop()
        self.cursor = max(0, min(self.cursor, len(self.text)))
        self.anchor = None
        self._last_op_kind = "undo"
        self._touch()
        return True

    def redo(self) -> bool:
        if not self._redo_stack:
            return False
        self._undo_stack.append((self.text, self.cursor))
        self.text, self.cursor = self._redo_stack.pop()
        self.cursor = max(0, min(self.cursor, len(self.text)))
        self.anchor = None
        self._last_op_kind = "redo"
        self._touch()
        return True

    # --- Cursor Navigation ---

    def _begin_move(self, extend: bool) -> None:
        if extend:
            if self.anchor is None:
                self.anchor = self.cursor
        else:
            self.anchor = None

    def move_left(self, extend: bool = False) -> None:
        if not extend:
            rng = self.selection_range()
            if rng is not None:
                self.cursor = rng[0]
                self.anchor = None
                self.preferred_vcol = None
                return
        self._begin_move(extend)
        if self.cursor > 0:
            self.cursor -= 1
        self.preferred_vcol = None

    def move_right(self, extend: bool = False) -> None:
        if not extend:
            rng = self.selection_range()
            if rng is not None:
                self.cursor = rng[1]
                self.anchor = None
                self.preferred_vcol = None
                return
        self._begin_move(extend)
        if self.cursor < len(self.text):
            self.cursor += 1
        self.preferred_vcol = None

    def move_line_start(self, extend: bool = False) -> None:
        self._begin_move(extend)
        ls, _ = self._line_bounds()
        self.cursor = ls
        self.preferred_vcol = None

    def move_line_end(self, extend: bool = False) -> None:
        self._begin_move(extend)
        _, le = self._line_bounds()
        self.cursor = le
        self.preferred_vcol = None

    def move_doc_start(self, extend: bool = False) -> None:
        self._begin_move(extend)
        self.cursor = 0
        self.preferred_vcol = None

    def move_doc_end(self, extend: bool = False) -> None:
        self._begin_move(extend)
        self.cursor = len(self.text)
        self.preferred_vcol = None

    def layout(self, wrap_width: int) -> WrappedLayout:
        return wrap_lines_with_cursor(self.text, max(1, wrap_width), self.cursor)

    def move_up(self, wrap_width: int, extend: bool = False) -> None:
        self._begin_move(extend)
        lay = self.layout(wrap_width)
        target_col = self.preferred_vcol if self.preferred_vcol is not None else lay.cursor_col
        if lay.cursor_row > 0:
            self.cursor = lay.cursor_index_at(lay.cursor_row - 1, target_col)
            self.preferred_vcol = target_col
        else:
            self.cursor = 0
            self.preferred_vcol = 0

    def move_down(self, wrap_width: int, extend: bool = False) -> None:
        self._begin_move(extend)
        lay = self.layout(wrap_width)
        target_col = self.preferred_vcol if self.preferred_vcol is not None else lay.cursor_col
        if lay.cursor_row + 1 < len(lay.rows):
            self.cursor = lay.cursor_index_at(lay.cursor_row + 1, target_col)
            self.preferred_vcol = target_col
        else:
            self.cursor = len(self.text)
            self.preferred_vcol = target_col

    def page_up(self, wrap_width: int, page_rows: int, extend: bool = False) -> None:
        self._begin_move(extend)
        lay = self.layout(wrap_width)
        target_col = self.preferred_vcol if self.preferred_vcol is not None else lay.cursor_col
        step = max(1, page_rows - 2)
        new_row = max(0, lay.cursor_row - step)
        self.cursor = lay.cursor_index_at(new_row, target_col)
        self.preferred_vcol = target_col

    def page_down(self, wrap_width: int, page_rows: int, extend: bool = False) -> None:
        self._begin_move(extend)
        lay = self.layout(wrap_width)
        target_col = self.preferred_vcol if self.preferred_vcol is not None else lay.cursor_col
        step = max(1, page_rows - 2)
        new_row = min(len(lay.rows) - 1, lay.cursor_row + step)
        self.cursor = lay.cursor_index_at(new_row, target_col)
        self.preferred_vcol = target_col

    def click_at(self, wrap_width: int, visual_row: int, visual_col: int, extend: bool = False) -> None:
        self._begin_move(extend)
        lay = self.layout(wrap_width)
        self.cursor = lay.cursor_index_at(visual_row, visual_col)
        self.preferred_vcol = None

    def ensure_cursor_visible(self, lay: WrappedLayout, viewport_rows: int) -> None:
        vp = max(1, viewport_rows)
        if lay.cursor_row < self.scroll_top:
            self.scroll_top = lay.cursor_row
        elif lay.cursor_row >= self.scroll_top + vp:
            self.scroll_top = lay.cursor_row - vp + 1
        max_scroll = max(0, len(lay.rows) - vp)
        self.scroll_top = max(0, min(self.scroll_top, max_scroll))
