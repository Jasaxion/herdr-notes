"""Headless-testable TUI state machine and adaptive ANSI renderer for Herdr Notes."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import time
from typing import Callable, Literal

from .editor import TextEditor
from .herdr_bridge import (
    CommandRunner,
    PluginContext,
    copy_to_clipboard,
    default_runner,
    inspect_target_agent,
    osc52_sequence,
    paste_to_pane,
    send_to_agent,
)
from .store import (
    UNCATEGORIZED,
    CodeBlock,
    Note,
    NoteStore,
    format_relative_time,
    git_sync,
    toggle_todo_line,
)
from .width import WrappedRow, fit_width, sanitize_line, string_width, truncate_to_width, wrap_lines_with_cursor

# Theme-adaptive ANSI SGR codes (inherits outer terminal default fg/bg — works on Flexoki Light & dark themes)
RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
UNDERLINE = "\x1b[4m"
REVERSE = "\x1b[7m"
FG_RED = "\x1b[31m"
FG_GREEN = "\x1b[32m"
FG_YELLOW = "\x1b[33m"
FG_BLUE = "\x1b[34m"
FG_MAGENTA = "\x1b[35m"
FG_CYAN = "\x1b[36m"

NARROW_THRESHOLD = 68
AUTOSAVE_DEBOUNCE_SECONDS = 0.40
DOUBLE_CLICK_SECONDS = 0.45

_TODO_CHECK_RE = re.compile(r"^(\s*[-*]\s*)\[([ xX])\]")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
_FENCE_RE = re.compile(r"^\s*```")
_QUOTE_RE = re.compile(r"^\s*>")


@dataclass(frozen=True)
class KeyEvent:
    """Normalized terminal keyboard event."""

    key: str  # e.g. "char", "enter", "esc", "tab", "shift+tab", "backspace", "up", "ctrl+s", ...
    text: str = ""


@dataclass(frozen=True)
class PasteEvent:
    """Atomic bracketed-paste text payload."""

    text: str


@dataclass(frozen=True)
class MouseEvent:
    """SGR mouse event (0-based col & row)."""

    button: int  # 0=left, 2=right, 64=wheel_up, 65=wheel_down
    col: int
    row: int
    pressed: bool


InputEvent = KeyEvent | PasteEvent | MouseEvent


@dataclass(frozen=True)
class RenderFrame:
    """Complete rendered frame with optional hardware cursor placement (1-based row/col)."""

    lines: list[str]
    cursor_visible: bool = False
    cursor_row: int = 1  # 1-based terminal row
    cursor_col: int = 1  # 1-based terminal col


@dataclass
class _ClickRegion:
    row: int
    col_start: int
    col_end: int  # exclusive
    action: str
    payload: str = ""


@dataclass
class _ModalState:
    kind: Literal["none", "folder_move", "folder_manage", "code_picker", "help"] = "none"
    selected: int = 0
    items: list[tuple[str, str]] = field(default_factory=list)  # (id_or_key, display_label)
    blocks: list[CodeBlock] = field(default_factory=list)


@dataclass
class _PromptState:
    kind: Literal[
        "none",
        "search",
        "new_folder_move",
        "new_folder_manage",
        "rename_folder",
        "confirm_send",
        "confirm_hard_delete",
        "confirm_empty_trash",
    ] = "none"
    label: str = ""
    value: str = ""
    cursor: int = 0
    target: str = ""  # extra context (e.g. folder being renamed, agent label, note_id)


class NotesApp:
    """Core interactive state machine and renderer for Herdr Notes."""

    def __init__(
        self,
        store: NoteStore,
        context: PluginContext | None = None,
        initial_mode: str = "open",
        initial_note_id: str = "",
        tty_emit: Callable[[bytes], bool] | None = None,
        herdr_runner: CommandRunner = default_runner,
        editor_label: str = "Helix",
    ) -> None:
        self.store = store
        self.context = context or PluginContext()
        self.tty_emit = tty_emit
        self.herdr_runner = herdr_runner
        self.editor_label = editor_label or "编辑器"

        self.view: Literal["all", "folder", "archived", "trash"] = "all"
        self.folder_filter: str = ""
        self.search_query: str = ""

        self.mode: Literal["browse", "edit"] = "browse"
        self.browse_focus: Literal["left", "right"] = "left"

        self.notes_list: list[Note] = []
        self.selected_idx: int = 0
        self.list_scroll: int = 0
        self.ephemeral_note_id: str | None = None

        self.editor = TextEditor("")
        self.preview_cursor_row: int = 0
        self.preview_scroll: int = 0
        self._preview_row_to_logical: list[int] = []

        self.modal = _ModalState()
        self.prompt = _PromptState()
        self.status_msg: str = ""
        self.status_tone: Literal["info", "ok", "warn", "err"] = "info"
        self.status_ts: float = 0.0

        self.quit: bool = False
        self.pending_external_edit: str | None = None  # note_id to hand off to $EDITOR

        self._last_cols: int = 104
        self._last_rows: int = 30
        self._last_edit_wrap_w: int = 60
        self._last_edit_vp_rows: int = 20
        self._last_left_w: int = 32
        self._last_right_x: int = 35
        self._last_item_h: int = 2
        self._click_regions: list[_ClickRegion] = []
        self._last_click_key: tuple[str, str] = ("", "")
        self._last_click_ts: float = 0.0
        self._drag_active: bool = False
        self._drag_start: tuple[int, int] = (0, 0)
        self._drag_last_row: int = 0
        self._drag_moved: bool = False
        self._visual_anchor_line: int | None = None
        self._browse_undo: tuple[str, str, int] | None = None
        self._pending_send_text: str | None = None
        self._edit_viewport_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._edit_drag_selecting: bool = False

        self._refresh_list(keep_id=initial_note_id or None)
        if initial_mode == "new":
            self._start_new_note()
        elif initial_note_id and self.current_note() and self.current_note().id == initial_note_id:
            self._set_status("✓ 已保存选中内容为新备忘", "ok")

    # --- State Helpers ---

    def current_note(self) -> Note | None:
        if 0 <= self.selected_idx < len(self.notes_list):
            return self.notes_list[self.selected_idx]
        return None

    def _set_status(self, msg: str, tone: Literal["info", "ok", "warn", "err"] = "info") -> None:
        self.status_msg = msg
        self.status_tone = tone
        self.status_ts = time.monotonic()

    def _clear_status(self) -> None:
        self.status_msg = ""

    def _refresh_list(self, keep_id: str | None = None) -> None:
        prev_id = keep_id if keep_id is not None else (self.current_note().id if self.current_note() else None)
        self.notes_list = self.store.query_notes(
            view=self.view,
            folder_filter=self.folder_filter,
            search=self.search_query,
        )
        if not self.notes_list:
            self.selected_idx = 0
            self.list_scroll = 0
            self.editor.load("")
            self.preview_cursor_row = 0
            self.preview_scroll = 0
            return

        new_idx = 0
        if prev_id:
            for i, note in enumerate(self.notes_list):
                if note.id == prev_id:
                    new_idx = i
                    break
            else:
                new_idx = max(0, min(self.selected_idx, len(self.notes_list) - 1))
        self.selected_idx = new_idx
        self._load_selected_into_editor()

    def _load_selected_into_editor(self) -> None:
        note = self.current_note()
        if note is None:
            self.editor.load("")
            self.preview_cursor_row = 0
            self.preview_scroll = 0
            return
        self.editor.load(note.body, cursor_end=True)
        self.preview_cursor_row = 0
        self.preview_scroll = 0

    def flush_dirty(self, announce: bool = False) -> None:
        """Immediately persist any unsaved editor modifications."""
        note = self.current_note()
        if note is None:
            self.editor.mark_saved()
            return
        if self.editor.dirty:
            note.body = self.editor.text
            if note.id == self.ephemeral_note_id and not note.body.strip():
                # Keep ephemeral until exit/leave-edit
                return
            self.store.save_note(note, touch_updated=True)
            self.editor.mark_saved()
            if self.ephemeral_note_id == note.id and note.body.strip():
                self.ephemeral_note_id = None
            if announce:
                self._set_status("✓ 已保存", "ok")

    def _cleanup_ephemeral_if_blank(self) -> None:
        if not self.ephemeral_note_id:
            return
        nid = self.ephemeral_note_id
        note = self.store.get(nid)
        if note is None:
            self.ephemeral_note_id = None
            return
        body = self.editor.text if (self.current_note() and self.current_note().id == nid) else note.body
        if not body.strip():
            self.store.discard_ephemeral(nid)
            self.ephemeral_note_id = None
            self.editor.mark_saved()
            self._refresh_list(keep_id="")
        else:
            note.body = body
            self.store.save_note(note, touch_updated=True)
            self.ephemeral_note_id = None
            self.editor.mark_saved()

    def tick(self) -> bool:
        """Periodic timer hook for debounced auto-save. Returns True if state changed."""
        if self.mode == "edit" and self.editor.dirty:
            if (time.monotonic() - self.editor.last_edit_ts) >= AUTOSAVE_DEBOUNCE_SECONDS:
                note = self.current_note()
                if note and (note.id != self.ephemeral_note_id or self.editor.text.strip()):
                    self.flush_dirty(announce=False)
                    return True
        return False

    def shutdown_flush(self) -> None:
        """Safe exit cleanup: flush dirty edits and discard blank ephemeral notes."""
        self.flush_dirty(announce=False)
        self._cleanup_ephemeral_if_blank()

    def apply_external_editor_result(self, note_id: str, new_body: str, changed: bool) -> None:
        """Reload note contents after returning from external `$EDITOR`."""
        self.pending_external_edit = None
        note = self.store.get(note_id)
        if note is None:
            return
        if changed:
            note.body = new_body.replace("\r\n", "\n").replace("\r", "\n")
            if note.id == self.ephemeral_note_id and not note.body.strip():
                self._cleanup_ephemeral_if_blank()
                return
            self.ephemeral_note_id = None
            self.store.save_note(note, touch_updated=True)
            self._refresh_list(keep_id=note.id)
            self._set_status("✓ 已从外部编辑器更新笔记", "ok")
        else:
            self._set_status("未检测到修改", "info")

    # --- Actions ---

    def _select_index(self, new_idx: int) -> None:
        if not self.notes_list:
            return
        clamped = max(0, min(new_idx, len(self.notes_list) - 1))
        if clamped != self.selected_idx:
            self._visual_anchor_line = None
            self.flush_dirty()
            self._cleanup_ephemeral_if_blank()
            if not self.notes_list:
                return
            self.selected_idx = max(0, min(clamped, len(self.notes_list) - 1))
            self._load_selected_into_editor()

    def _switch_view(self, view: Literal["all", "folder", "archived", "trash"], folder: str = "") -> None:
        self._visual_anchor_line = None
        self.flush_dirty()
        self._cleanup_ephemeral_if_blank()
        self.mode = "browse"
        self.browse_focus = "left"
        self.view = view
        if view == "folder" and folder:
            self.folder_filter = folder
        elif view != "folder":
            self.folder_filter = ""
        self._refresh_list(keep_id="")

    def _start_new_note(self) -> None:
        self._visual_anchor_line = None
        self.flush_dirty()
        self._cleanup_ephemeral_if_blank()
        target_folder = ""
        if self.view == "folder" and self.folder_filter and self.folder_filter != UNCATEGORIZED:
            if not self.store.is_folder_archived(self.folder_filter):
                target_folder = self.folder_filter
        elif self.view in ("archived", "trash"):
            self.view = "all"
            self.folder_filter = ""
        self.search_query = ""
        note = self.store.create_note(body="", folder=target_folder, pinned=False, persist=False)
        self.ephemeral_note_id = note.id
        self._refresh_list(keep_id=note.id)
        self.mode = "edit"
        self.browse_focus = "right"
        self.editor.load("", cursor_end=True)
        self._set_status("正在新建备忘（输入即自动保存，Esc 返回列表）", "info")

    def _enter_edit(self) -> None:
        note = self.current_note()
        if note is None:
            self._start_new_note()
            return
        if note.is_deleted:
            self._set_status("回收站中的笔记不可直接编辑，请先按 u 恢复", "warn")
            return
        self._visual_anchor_line = None
        self.mode = "edit"
        self.browse_focus = "right"
        self.editor.load(note.body, cursor_end=True)
        self._clear_status()

    def _leave_edit(self) -> None:
        self._edit_drag_selecting = False
        self.editor.clear_selection()
        self.flush_dirty()
        was_blank = (
            self.ephemeral_note_id is not None
            and self.current_note() is not None
            and self.current_note().id == self.ephemeral_note_id
            and not self.editor.text.strip()
        )
        self._cleanup_ephemeral_if_blank()
        self.mode = "browse"
        if self._last_cols < NARROW_THRESHOLD:
            self.browse_focus = "left" if was_blank else "right"
        else:
            self.browse_focus = "left"
        if not was_blank and self.current_note():
            keep = self.current_note().id
            self._refresh_list(keep_id=keep)
            self._set_status("✓ 已自动保存", "ok")
        elif was_blank:
            self._set_status("空白备忘未保存", "info")

    def _request_external_edit(self) -> None:
        note = self.current_note()
        if note is None:
            self._start_new_note()
            note = self.current_note()
        if note is None:
            return
        if note.is_deleted:
            self._set_status("请先按 u 恢复回收站笔记再编辑", "warn")
            return
        self.flush_dirty()
        if note.id == self.ephemeral_note_id:
            self.store.save_note(note, touch_updated=False)
        self.pending_external_edit = note.id

    def _copy_text(self, text: str, label: str = "全文") -> None:
        if not text.strip():
            self._set_status("当前内容为空，无可复制文本", "warn")
            return
        ok, channel = copy_to_clipboard(text, tty_emit=self.tty_emit)
        if ok:
            self._set_status(f"✓ 已复制{label} ({len(text)} 字符 · {channel})", "ok")
        else:
            self._set_status(f"✗ 复制失败: {channel}", "err")

    def _emit_osc52_only(self, text: str) -> bool:
        """Fast in-memory OSC 52 write (zero subprocesses) to keep remote client clipboard synced."""
        if not text or self.tty_emit is None:
            return False
        return self.tty_emit(osc52_sequence(text))

    def _sync_edit_selection_clipboard(self, full_copy: bool = False) -> None:
        """Auto-copy Edit selection via OSC 52 so macOS Cmd+V works even if host terminal swallows Cmd+C."""
        if not self.editor.has_selection():
            return
        sel = self.editor.selected_text()
        if full_copy:
            ok, _ = copy_to_clipboard(sel, tty_emit=self.tty_emit)
            if ok:
                self._set_status(f"✓ 已选中并复制 {len(sel)} 字（可直接 Cmd+V · Ctrl+P 填入 · Del 删除）", "ok")
            else:
                self._set_status(f"已选 {len(sel)} 字：Ctrl+P 填入 / Ctrl+C 复制 / Del 删除", "info")
        else:
            self._emit_osc52_only(sel)

    def _open_code_picker(self) -> None:
        note = self.current_note()
        if note is None:
            return
        blocks = note.code_blocks
        if not blocks:
            self._set_status("当前笔记没有 ``` 代码块（可按 y 复制全文）", "warn")
            return
        if len(blocks) == 1:
            blk = blocks[0]
            self._copy_text(blk.content, f"代码块 [{blk.lang}] ({blk.line_count}行)")
            return
        items = [
            (str(i), f"{i + 1}. [{b.lang}] ({b.line_count}行)  {b.preview}")
            for i, b in enumerate(blocks)
        ]
        self.modal = _ModalState(kind="code_picker", selected=0, items=items, blocks=blocks)

    def _deliver_paste(self, text: str) -> None:
        self.flush_dirty()
        ok, msg = paste_to_pane(self.context.target_pane_id, text, runner=self.herdr_runner)
        if ok:
            self._set_status(msg, "ok")
            self.shutdown_flush()
            self.quit = True
        else:
            self._set_status(msg, "warn")

    def _start_confirm_send(self, text_override: str | None = None) -> None:
        note = self.current_note()
        payload = text_override if text_override is not None else (note.body if note else "")
        if not payload.strip():
            self._set_status("当前内容为空，无可发送文本", "warn")
            return
        self.flush_dirty()
        check = inspect_target_agent(self.context.target_pane_id, runner=self.herdr_runner)
        if check.status != "ready":
            if check.status == "plain_pane":
                self._set_status("⚠ 目标面板未检测到受支持的 Agent（可按 p 填入或 y 复制）", "warn")
            else:
                self._set_status(f"⚠ {check.message}", "warn")
            return
        target_label = check.agent_name or check.agent_kind or self.context.target_pane_id
        scope = "所选文本" if text_override is not None else "全文"
        self._pending_send_text = text_override
        self.prompt = _PromptState(
            kind="confirm_send",
            label=f"确认将{scope}发送给 Agent [{target_label}] 并回车执行？(Enter/y 确认, Esc 取消)",
            target=note.id if note else "",
        )

    def _execute_send(self) -> None:
        note = self.current_note()
        payload = self._pending_send_text if self._pending_send_text is not None else (note.body if note else "")
        self._pending_send_text = None
        if not payload.strip():
            return
        ok, msg = send_to_agent(self.context.target_pane_id, payload, runner=self.herdr_runner)
        if ok:
            self._set_status(msg, "ok")
            self.shutdown_flush()
            self.quit = True
        else:
            self._set_status(msg, "err")

    # --- Browse Visual Line / Paragraph Selection ---

    def _current_preview_logical_line(self) -> int:
        if 0 <= self.preview_cursor_row < len(self._preview_row_to_logical):
            return self._preview_row_to_logical[self.preview_cursor_row]
        return 0

    def _visual_line_range(self) -> tuple[int, int] | None:
        if self._visual_anchor_line is None or self.current_note() is None:
            return None
        cur = self._current_preview_logical_line()
        return (min(self._visual_anchor_line, cur), max(self._visual_anchor_line, cur))

    def _visual_selected_text(self) -> str:
        note = self.current_note()
        rng = self._visual_line_range()
        if note is None or rng is None:
            return ""
        lines = note.body.splitlines()
        if not lines:
            return ""
        l0 = max(0, min(rng[0], len(lines) - 1))
        l1 = max(0, min(rng[1], len(lines) - 1))
        return "\n".join(lines[l0 : l1 + 1])

    def _expand_visual_to_paragraph(self) -> None:
        note = self.current_note()
        if note is None:
            return
        lines = note.body.splitlines()
        if not lines:
            return
        cur = max(0, min(self._current_preview_logical_line(), len(lines) - 1))

        # Check if inside a fenced code block
        in_fence = False
        fence_start = -1
        for i, ln in enumerate(lines):
            if _FENCE_RE.match(ln):
                if not in_fence:
                    in_fence = True
                    fence_start = i
                else:
                    if fence_start <= cur <= i:
                        start_l, end_l = fence_start, i
                        self._visual_anchor_line = start_l
                        self._move_preview_to_logical_line(end_l, prefer_last=True)
                        return
                    in_fence = False

        # Contiguous non-blank paragraph lines
        start_l = cur
        while start_l > 0 and lines[start_l - 1].strip():
            start_l -= 1
        end_l = cur
        while end_l + 1 < len(lines) and lines[end_l + 1].strip():
            end_l += 1
        self._visual_anchor_line = start_l
        self._move_preview_to_logical_line(end_l, prefer_last=True)

    def _move_preview_to_logical_line(self, logical_line: int, prefer_last: bool = False) -> None:
        matches = [i for i, ll in enumerate(self._preview_row_to_logical) if ll == logical_line]
        if matches:
            self.preview_cursor_row = matches[-1] if prefer_last else matches[0]

    def _delete_visual_selection(self) -> None:
        note = self.current_note()
        rng = self._visual_line_range()
        if note is None or rng is None or note.is_deleted:
            return
        lines = note.body.splitlines()
        if not lines:
            self._visual_anchor_line = None
            return
        l0 = max(0, min(rng[0], len(lines) - 1))
        l1 = max(0, min(rng[1], len(lines) - 1))
        removed = l1 - l0 + 1
        self._browse_undo = (note.id, note.body, l0)
        remaining = lines[:l0] + lines[l1 + 1 :]
        note.body = ("\n".join(remaining) + "\n") if remaining else ""
        self.store.save_note(note, touch_updated=True)
        self.editor.load(note.body, cursor_end=True)
        self._visual_anchor_line = None
        self.preview_cursor_row = max(0, min(l0, max(0, len(remaining) - 1)))
        self._set_status(f"✓ 已删除所选 {removed} 行（按 u 可撤销）", "ok")

    def _toggle_todo_at_logical_line(self, logical_line: int) -> bool:
        note = self.current_note()
        if note is None or note.is_deleted:
            return False
        new_body, changed = toggle_todo_line(note.body, logical_line)
        if not changed:
            return False
        note.body = new_body
        self.store.save_note(note, touch_updated=True)
        self.editor.load(note.body, cursor_end=True)
        done, total = note.todo_progress
        self._set_status(f"✓ 待办进度更新 ({done}/{total})", "ok")
        return True

    def _focus_first_todo(self) -> None:
        note = self.current_note()
        if note is None or note.is_deleted:
            return
        lines = note.body.splitlines()
        target_line = -1
        for i, ln in enumerate(lines):
            m = _TODO_CHECK_RE.match(ln)
            if m and m.group(2) == " ":
                target_line = i
                break
        if target_line == -1:
            for i, ln in enumerate(lines):
                if _TODO_CHECK_RE.match(ln):
                    target_line = i
                    break
        if target_line == -1:
            self._set_status("当前笔记没有 `- [ ]` 待办项", "info")
            return
        self.browse_focus = "right"
        # Map logical line to first matching visual row if available
        for vrow, lline in enumerate(self._preview_row_to_logical):
            if lline == target_line:
                self.preview_cursor_row = vrow
                break
        self._set_status("已定位待办行：按 Space/x 勾选切换，h 返回列表", "info")

    def _open_folder_move_modal(self) -> None:
        note = self.current_note()
        if note is None or note.is_deleted:
            return
        items: list[tuple[str, str]] = [(UNCATEGORIZED, "未分类")]
        for f in self.store.list_folders():
            suffix = " [归档]" if f.archived else ""
            mark = "  (当前)" if note.folder == f.name else ""
            items.append((f.name, f"{f.name} ({f.count}){suffix}{mark}"))
        items.append(("__new__", "+ 新建文件夹并移入..."))
        sel = 0
        for idx, (fid, _) in enumerate(items):
            if (not note.folder and fid == UNCATEGORIZED) or (note.folder and fid == note.folder):
                sel = idx
                break
        self.modal = _ModalState(kind="folder_move", selected=sel, items=items)

    def _open_folder_manage_modal(self) -> None:
        items: list[tuple[str, str]] = [
            ("__all__", f"全部活动笔记 ({self.store.active_count()})"),
            (UNCATEGORIZED, f"未分类 ({self.store.uncategorized_count()})"),
        ]
        for f in self.store.list_folders():
            suffix = "  [已归档]" if f.archived else ""
            items.append((f.name, f"{f.name} ({f.count}){suffix}"))
        sel = 0
        if self.view == "folder" and self.folder_filter:
            for idx, (fid, _) in enumerate(items):
                if fid == self.folder_filter:
                    sel = idx
                    break
        self.modal = _ModalState(kind="folder_manage", selected=sel, items=items)

    def _run_git_sync(self) -> None:
        self.flush_dirty()
        self._cleanup_ephemeral_if_blank()
        ok, msg = git_sync(self.store.notes_dir)
        if ok:
            keep = self.current_note().id if self.current_note() else None
            self.store.reload()
            self._refresh_list(keep_id=keep)
            self._set_status(msg, "ok")
        else:
            self._set_status(msg, "warn")

    # --- Event Dispatch ---

    def handle_event(self, ev: InputEvent) -> None:
        if isinstance(ev, MouseEvent):
            self._handle_mouse(ev)
            return
        if isinstance(ev, PasteEvent):
            self._handle_paste(ev)
            return
        if isinstance(ev, KeyEvent):
            self._handle_key(ev)

    def _handle_paste(self, ev: PasteEvent) -> None:
        if self.prompt.kind in ("search", "new_folder_move", "new_folder_manage", "rename_folder"):
            single = ev.text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
            self.prompt.value = (
                self.prompt.value[: self.prompt.cursor] + single + self.prompt.value[self.prompt.cursor :]
            )
            self.prompt.cursor += len(single)
            if self.prompt.kind == "search":
                self.search_query = self.prompt.value
                self._refresh_list()
            return
        if self.mode == "edit":
            self.editor.insert_paste(ev.text)
            self._set_status(f"已粘贴 {len(ev.text)} 字符", "info")

    def _handle_key(self, ev: KeyEvent) -> None:
        k = ev.key

        # Global emergency save & quit
        if k == "ctrl+q":
            self.shutdown_flush()
            self.quit = True
            return

        # Global macOS Cmd+C (forwarded via Kitty CSI-u) copies active selection or current note
        if k == "super+c" and self.prompt.kind == "none" and self.modal.kind == "none":
            if self.mode == "edit" and self.editor.has_selection():
                self._copy_text(self.editor.selected_text(), "所选文本")
            elif self.mode == "browse" and self._visual_anchor_line is not None:
                sel = self._visual_selected_text()
                self._visual_anchor_line = None
                self._copy_text(sel, "所选段落")
            elif self.current_note():
                self._copy_text(self.current_note().body, "全文")
            return

        # Ctrl+C: copy selection in Edit mode if text is selected; otherwise safe cancel/back/quit
        if k == "ctrl+c":
            if self.mode == "edit" and self.prompt.kind == "none" and self.modal.kind == "none" and self.editor.has_selection():
                self._copy_text(self.editor.selected_text(), "所选文本")
                return
            if self.prompt.kind != "none":
                self._handle_prompt_key(KeyEvent("esc"))
            elif self.modal.kind != "none":
                self.modal = _ModalState()
            elif self.mode == "edit":
                self._leave_edit()
            elif self._visual_anchor_line is not None:
                self._visual_anchor_line = None
                self._set_status("已取消选区", "info")
            else:
                self.shutdown_flush()
                self.quit = True
            return

        # 1. Inline prompt has highest priority
        if self.prompt.kind != "none":
            self._handle_prompt_key(ev)
            return

        # 2. Active modal dialog
        if self.modal.kind != "none":
            self._handle_modal_key(ev)
            return

        # 3. Edit mode
        if self.mode == "edit":
            self._handle_edit_key(ev)
            return

        # 4. Browse mode
        self._handle_browse_key(ev)

    def _handle_prompt_key(self, ev: KeyEvent) -> None:
        k = ev.key
        p = self.prompt

        # Confirmation prompts
        if p.kind in ("confirm_send", "confirm_hard_delete", "confirm_empty_trash"):
            if k == "esc" or (k == "char" and ev.text.lower() == "n"):
                self.prompt = _PromptState()
                self._set_status("已取消", "info")
                return
            confirmed = k == "enter" or (k == "char" and ev.text.lower() == "y")
            if p.kind == "confirm_hard_delete" and k == "char" and ev.text == "d":
                confirmed = True
            if p.kind == "confirm_empty_trash" and k == "char" and ev.text == "D":
                confirmed = True
            if not confirmed:
                return
            kind = p.kind
            target = p.target
            self.prompt = _PromptState()
            if kind == "confirm_send":
                self._execute_send()
            elif kind == "confirm_hard_delete":
                if self.store.hard_delete(target):
                    self._refresh_list(keep_id="")
                    self._set_status("✓ 已彻底删除笔记", "ok")
            elif kind == "confirm_empty_trash":
                count = self.store.empty_trash()
                self._refresh_list(keep_id="")
                self._set_status(f"✓ 已清空回收站 ({count} 条)", "ok")
            return

        # Text input prompts
        if k == "esc":
            was_search = p.kind == "search"
            self.prompt = _PromptState()
            if was_search:
                self.search_query = ""
                self._refresh_list()
                self._set_status("已清除搜索", "info")
            return

        if k == "enter":
            val = p.value.strip()
            kind = p.kind
            target = p.target
            self.prompt = _PromptState()
            if kind == "search":
                self.search_query = val
                self._refresh_list()
            elif kind == "new_folder_move":
                if val:
                    created = self.store.create_folder(val)
                    note = self.current_note()
                    if created and note:
                        self.store.move_to_folder(note.id, created)
                        self._refresh_list(keep_id=note.id)
                        self._set_status(f"✓ 已新建文件夹「{created}」并移入", "ok")
            elif kind == "new_folder_manage":
                if val:
                    created = self.store.create_folder(val)
                    if created:
                        self._set_status(f"✓ 已新建文件夹「{created}」", "ok")
                        self._open_folder_manage_modal()
            elif kind == "rename_folder":
                if val and self.store.rename_folder(target, val):
                    if self.folder_filter == target:
                        self.folder_filter = val
                    self._refresh_list()
                    self._set_status(f"✓ 文件夹已重命名为「{val}」", "ok")
                    self._open_folder_manage_modal()
            return

        # Live navigation inside search
        if p.kind == "search" and k in ("up", "down", "ctrl+p", "ctrl+n"):
            delta = -1 if k in ("up", "ctrl+p") else 1
            self._select_index(self.selected_idx + delta)
            return

        if k == "backspace":
            if p.cursor > 0:
                p.value = p.value[: p.cursor - 1] + p.value[p.cursor :]
                p.cursor -= 1
        elif k == "delete":
            if p.cursor < len(p.value):
                p.value = p.value[: p.cursor] + p.value[p.cursor + 1 :]
        elif k in ("left", "ctrl+b"):
            p.cursor = max(0, p.cursor - 1)
        elif k in ("right", "ctrl+f"):
            p.cursor = min(len(p.value), p.cursor + 1)
        elif k in ("home", "ctrl+a"):
            p.cursor = 0
        elif k in ("end", "ctrl+e"):
            p.cursor = len(p.value)
        elif k == "ctrl+u":
            p.value = p.value[p.cursor :]
            p.cursor = 0
        elif k == "char" and ev.text:
            p.value = p.value[: p.cursor] + ev.text + p.value[p.cursor :]
            p.cursor += len(ev.text)

        if p.kind == "search":
            self.search_query = p.value
            self._refresh_list()

    def _handle_modal_key(self, ev: KeyEvent) -> None:
        k = ev.key
        m = self.modal

        if m.kind == "help":
            if k in ("esc", "enter", "q") or (k == "char" and ev.text in ("?", "q")):
                self.modal = _ModalState()
            return

        if k == "esc" or (k == "char" and ev.text == "q"):
            self.modal = _ModalState()
            return

        if k in ("up", "ctrl+p") or (k == "char" and ev.text == "k"):
            if m.items:
                m.selected = (m.selected - 1) % len(m.items)
            return
        if k in ("down", "ctrl+n") or (k == "char" and ev.text == "j"):
            if m.items:
                m.selected = (m.selected + 1) % len(m.items)
            return

        if m.kind == "code_picker":
            if k == "char" and ev.text.isdigit() and ev.text != "0":
                idx = int(ev.text) - 1
                if 0 <= idx < len(m.blocks):
                    blk = m.blocks[idx]
                    self.modal = _ModalState()
                    self._copy_text(blk.content, f"代码块 #{idx + 1} [{blk.lang}]")
                return
            if not m.blocks:
                self.modal = _ModalState()
                return
            blk = m.blocks[max(0, min(m.selected, len(m.blocks) - 1))]
            if k == "enter" or (k == "char" and ev.text == "y"):
                self.modal = _ModalState()
                self._copy_text(blk.content, f"代码块 #{blk.index + 1} [{blk.lang}]")
            elif k == "char" and ev.text == "p":
                self.modal = _ModalState()
                self._deliver_paste(blk.content)
            return

        if m.kind == "folder_move":
            if k == "char" and ev.text == "+":
                self.modal = _ModalState()
                self.prompt = _PromptState(kind="new_folder_move", label="新建文件夹名称: ")
                return
            if k == "enter" and m.items:
                fid, _ = m.items[m.selected]
                self.modal = _ModalState()
                if fid == "__new__":
                    self.prompt = _PromptState(kind="new_folder_move", label="新建文件夹名称: ")
                    return
                note = self.current_note()
                if note:
                    self.store.move_to_folder(note.id, fid)
                    self._refresh_list(keep_id=note.id)
                    label = "未分类" if fid == UNCATEGORIZED else f"「{fid}」"
                    self._set_status(f"✓ 已移入 {label}", "ok")
            return

        if m.kind == "folder_manage":
            if k == "char" and ev.text == "+":
                self.modal = _ModalState()
                self.prompt = _PromptState(kind="new_folder_manage", label="新建文件夹名称: ")
                return
            if not m.items:
                return
            fid, _ = m.items[m.selected]
            if k == "enter":
                self.modal = _ModalState()
                if fid == "__all__":
                    self._switch_view("all")
                else:
                    self._switch_view("folder", folder=fid)
            elif k == "char" and ev.text == "r":
                if fid in ("__all__", UNCATEGORIZED):
                    self._set_status("系统视图不可重命名", "warn")
                    return
                self.modal = _ModalState()
                self.prompt = _PromptState(
                    kind="rename_folder",
                    label=f"重命名「{fid}」为: ",
                    value=fid,
                    cursor=len(fid),
                    target=fid,
                )
            elif k == "char" and ev.text == "a":
                if fid in ("__all__", UNCATEGORIZED):
                    self._set_status("系统视图不可归档", "warn")
                    return
                archived = self.store.toggle_archive_folder(fid)
                self._refresh_list()
                self._open_folder_manage_modal()
                state_str = "已归档" if archived else "已取消归档"
                self._set_status(f"✓ 文件夹「{fid}」{state_str}", "ok")
            elif k == "char" and ev.text == "d":
                if fid in ("__all__", UNCATEGORIZED):
                    self._set_status("系统视图不可删除", "warn")
                    return
                moved = self.store.delete_folder(fid)
                if self.folder_filter == fid:
                    self._switch_view("all")
                else:
                    self._refresh_list()
                self._open_folder_manage_modal()
                self._set_status(f"✓ 已删除文件夹「{fid}」（{moved} 条笔记安全移至未分类）", "ok")

    def _handle_edit_key(self, ev: KeyEvent) -> None:
        k = ev.key
        w = max(1, self._last_edit_wrap_w)
        vp = max(1, self._last_edit_vp_rows)

        if k == "esc":
            if self.editor.has_selection() or self.editor.anchor is not None:
                self.editor.clear_selection()
                self._set_status("已取消选区", "info")
                return
            self._leave_edit()
            return
        if k == "ctrl+space":
            active = self.editor.toggle_mark()
            self._set_status("已标记选区起点（方向键扩选）" if active else "已取消选区", "info")
            return
        if k == "super+a":
            if self.editor.select_all():
                self._sync_edit_selection_clipboard(full_copy=True)
            return
        if k in ("ctrl+x", "super+x"):
            if self.editor.has_selection():
                sel = self.editor.selected_text()
                self._copy_text(sel, "所选文本")
                self.editor.delete_selection()
                self._set_status(f"✓ 已剪切所选 ({len(sel)} 字符)", "ok")
            return
        if k in ("ctrl+p", "super+p"):
            if self.editor.has_selection():
                self._deliver_paste(self.editor.selected_text())
            return
        if k in ("ctrl+s", "super+s"):
            self.flush_dirty(announce=True)
            return
        if k == "ctrl+g":
            self._request_external_edit()
            return
        if k in ("ctrl+z", "super+z"):
            if self.editor.undo():
                self._set_status("已撤销", "info")
            return
        if k in ("ctrl+y", "super+shift+z", "super+y"):
            if self.editor.redo():
                self._set_status("已重做", "info")
            return
        if k == "enter":
            self.editor.newline_smart()
            return
        if k == "tab":
            self.editor.indent()
            return
        if k == "shift+tab":
            self.editor.unindent()
            return
        if k == "backspace":
            self.editor.backspace()
            return
        if k == "delete":
            self.editor.delete_forward()
            return
        if k in ("ctrl+w", "alt+backspace"):
            self.editor.delete_word_back()
            return
        if k == "ctrl+u":
            self.editor.kill_to_line_start()
            return
        if k == "ctrl+k":
            self.editor.kill_to_line_end()
            return
        if k == "left":
            self.editor.move_left()
            return
        if k == "right":
            self.editor.move_right()
            return
        if k == "up":
            self.editor.move_up(w)
            return
        if k == "down":
            self.editor.move_down(w)
            return
        if k == "shift+left":
            self.editor.move_left(extend=True)
            self._sync_edit_selection_clipboard(full_copy=False)
            return
        if k == "shift+right":
            self.editor.move_right(extend=True)
            self._sync_edit_selection_clipboard(full_copy=False)
            return
        if k == "shift+up":
            self.editor.move_up(w, extend=True)
            self._sync_edit_selection_clipboard(full_copy=False)
            return
        if k == "shift+down":
            self.editor.move_down(w, extend=True)
            self._sync_edit_selection_clipboard(full_copy=False)
            return
        if k == "shift+home":
            self.editor.move_line_start(extend=True)
            self._sync_edit_selection_clipboard(full_copy=False)
            return
        if k == "shift+end":
            self.editor.move_line_end(extend=True)
            self._sync_edit_selection_clipboard(full_copy=False)
            return
        if k in ("home", "ctrl+a"):
            self.editor.move_line_start()
            return
        if k in ("end", "ctrl+e"):
            self.editor.move_line_end()
            return
        if k == "pageup":
            self.editor.page_up(w, vp)
            return
        if k == "pagedown":
            self.editor.page_down(w, vp)
            return
        if k == "char" and ev.text:
            self.editor.insert_char(ev.text)

    def _handle_browse_key(self, ev: KeyEvent) -> None:
        k = ev.key
        ch = ev.text if k == "char" else ""

        # Exit / Cancel selection / Narrow back
        if k == "esc":
            if self._visual_anchor_line is not None:
                self._visual_anchor_line = None
                self._set_status("已取消选区", "info")
                return
            if self.search_query:
                self.search_query = ""
                self._refresh_list()
                self._set_status("已清除搜索筛选", "info")
                return
            if self.browse_focus == "right":
                self.browse_focus = "left"
                return
            self.shutdown_flush()
            self.quit = True
            return
        if ch == "q":
            self.shutdown_flush()
            self.quit = True
            return

        # Visual line / paragraph selection toggle (`v`)
        if ch == "v":
            note = self.current_note()
            if note is None or note.is_deleted:
                return
            if self._visual_anchor_line is None:
                self.browse_focus = "right"
                self._visual_anchor_line = self._current_preview_logical_line()
                self._emit_osc52_only(self._visual_selected_text())
                self._set_status("可视选行：j/k 或点击扩选，再按 v 选整段，y 复制 / p 填入 / d 删除", "info")
            else:
                self._expand_visual_to_paragraph()
                self._emit_osc52_only(self._visual_selected_text())
                self._set_status("已扩选至当前段落（已同步剪贴板 · p 填入 / d 删除）", "info")
            return

        # Delete selected lines via Backspace/Delete while visual selection is active
        if self._visual_anchor_line is not None and k in ("backspace", "delete"):
            self._delete_visual_selection()
            return

        # Help
        if ch == "?":
            self.modal = _ModalState(kind="help")
            return

        # View Tabs 1-4 & [ / ]
        if ch == "1":
            self._switch_view("all")
            return
        if ch == "2":
            self._open_folder_manage_modal()
            return
        if ch == "3":
            self._switch_view("archived")
            return
        if ch == "4":
            self._switch_view("trash")
            return
        if ch in ("[", "]"):
            order: list[Literal["all", "folder", "archived", "trash"]] = ["all", "archived", "trash"]
            cur_i = order.index(self.view) if self.view in order else 0
            nxt = order[(cur_i + (1 if ch == "]" else -1)) % len(order)]
            self._switch_view(nxt)
            return

        # Search
        if ch == "/" or k == "ctrl+f":
            self.prompt = _PromptState(
                kind="search",
                label="搜索: ",
                value=self.search_query,
                cursor=len(self.search_query),
            )
            return

        # Pane focus toggle
        if k == "tab":
            if self.current_note() is not None:
                self._visual_anchor_line = None
                self.browse_focus = "right" if self.browse_focus == "left" else "left"
            return
        if k == "left" or ch == "h":
            self._visual_anchor_line = None
            self.browse_focus = "left"
            return
        if k == "right" or ch == "l":
            if self.current_note() is not None:
                self.browse_focus = "right"
            return

        # Navigation (Left note list vs Right preview lines)
        if self.browse_focus == "right":
            max_row = max(0, len(self._preview_row_to_logical) - 1)
            if k in ("up", "ctrl+p") or ch == "k":
                self.preview_cursor_row = max(0, self.preview_cursor_row - 1)
                if self._visual_anchor_line is not None:
                    self._emit_osc52_only(self._visual_selected_text())
                return
            if k in ("down", "ctrl+n") or ch == "j":
                self.preview_cursor_row = min(max_row, self.preview_cursor_row + 1)
                if self._visual_anchor_line is not None:
                    self._emit_osc52_only(self._visual_selected_text())
                return
            if k == "pageup":
                self.preview_cursor_row = max(0, self.preview_cursor_row - max(1, self._last_edit_vp_rows - 2))
                return
            if k == "pagedown":
                self.preview_cursor_row = min(max_row, self.preview_cursor_row + max(1, self._last_edit_vp_rows - 2))
                return
            if ch in (" ", "x"):
                if 0 <= self.preview_cursor_row < len(self._preview_row_to_logical):
                    ll = self._preview_row_to_logical[self.preview_cursor_row]
                    if not self._toggle_todo_at_logical_line(ll):
                        self._set_status("当前光标行不是 `- [ ]` 待办项", "info")
                return
        else:
            if k in ("up", "ctrl+p") or ch == "k":
                self._select_index(self.selected_idx - 1)
                return
            if k in ("down", "ctrl+n") or ch == "j":
                self._select_index(self.selected_idx + 1)
                return
            if k == "pageup":
                self._select_index(self.selected_idx - 5)
                return
            if k == "pagedown":
                self._select_index(self.selected_idx + 5)
                return
            if k == "home" or ch == "g":
                self._select_index(0)
                return
            if k == "end" or ch == "G":
                self._select_index(len(self.notes_list) - 1)
                return
            if ch == "x":
                self._focus_first_todo()
                return

        # CRUD, Organization & Herdr Actions
        if ch == "n":
            self._start_new_note()
            return
        if ch == "i" or (k == "enter" and (self.browse_focus == "right" or self._last_cols >= NARROW_THRESHOLD)):
            self._enter_edit()
            return
        if k == "enter" and self._last_cols < NARROW_THRESHOLD and self.browse_focus == "left":
            if self.current_note() is not None:
                self.browse_focus = "right"
            return
        if ch == "e":
            self._request_external_edit()
            return
        if ch == "f":
            self._open_folder_manage_modal()
            return
        if ch == "m":
            self._open_folder_move_modal()
            return
        if ch in ("*", "t"):
            note = self.current_note()
            if note and not note.is_deleted:
                updated = self.store.toggle_pin(note.id)
                self._refresh_list(keep_id=note.id)
                if updated:
                    self._set_status("✓ 已置顶" if updated.pinned else "已取消置顶", "ok")
            return
        if ch == "a":
            note = self.current_note()
            if note and not note.is_deleted:
                was_arch = self.store.is_note_effectively_archived(note)
                self.store.toggle_archive(note.id)
                self._refresh_list(keep_id="" if self.view in ("all", "archived") else note.id)
                self._set_status("✓ 已取消归档" if was_arch else "✓ 已移入归档", "ok")
            return
        if ch == "d":
            if self._visual_anchor_line is not None:
                self._delete_visual_selection()
                return
            note = self.current_note()
            if note is None:
                return
            if note.is_deleted:
                self.prompt = _PromptState(
                    kind="confirm_hard_delete",
                    label=f"彻底删除「{truncate_to_width(note.title, 24)}」？此操作不可恢复 (Enter/d 确认, Esc 取消)",
                    target=note.id,
                )
            else:
                self.store.soft_delete(note.id)
                self._refresh_list(keep_id="")
                self._set_status("已移入回收站（按 4 查看或 u 恢复）", "info")
            return
        if ch in ("u", "r"):
            note = self.current_note()
            if note and note.is_deleted:
                self.store.restore(note.id)
                self._refresh_list(keep_id="")
                self._set_status("✓ 已恢复笔记", "ok")
                return
            if ch == "u" and self._browse_undo is not None:
                uid, old_body, restore_line = self._browse_undo
                target = self.store.get(uid)
                if target and not target.is_deleted:
                    target.body = old_body
                    self.store.save_note(target, touch_updated=True)
                    self._browse_undo = None
                    self._refresh_list(keep_id=uid)
                    self.preview_cursor_row = max(0, restore_line)
                    self._set_status("✓ 已撤销删除的段落", "ok")
            return
        if ch == "D" and self.view == "trash":
            cnt = self.store.trash_count()
            if cnt > 0:
                self.prompt = _PromptState(
                    kind="confirm_empty_trash",
                    label=f"清空回收站全部 {cnt} 条笔记？不可恢复 (Enter/D 确认, Esc 取消)",
                )
            return
        if ch == "y":
            if self._visual_anchor_line is not None:
                sel = self._visual_selected_text()
                self._visual_anchor_line = None
                self._copy_text(sel, "所选段落")
                return
            note = self.current_note()
            if note:
                self._copy_text(note.body, "全文")
            return
        if ch == "c":
            self._open_code_picker()
            return
        if ch == "p":
            if self._visual_anchor_line is not None:
                sel = self._visual_selected_text()
                self._visual_anchor_line = None
                self._deliver_paste(sel)
                return
            note = self.current_note()
            if note:
                self._deliver_paste(note.body)
            return
        if ch == "P":
            if self._visual_anchor_line is not None:
                sel = self._visual_selected_text()
                self._visual_anchor_line = None
                self._start_confirm_send(sel)
                return
            self._start_confirm_send()
            return
        if ch == "S":
            self._run_git_sync()
            return

    def _scroll_at(self, col: int, delta: int) -> None:
        """Scroll modal, right pane, or left list by `delta` rows (>0 scrolls down)."""
        if delta == 0:
            return
        if self.modal.kind in ("folder_move", "folder_manage", "code_picker") and self.modal.items:
            self.modal.selected = max(0, min(len(self.modal.items) - 1, self.modal.selected + delta))
            return
        over_right = self._last_cols < NARROW_THRESHOLD and (self.browse_focus == "right" or self.mode == "edit")
        if self._last_cols >= NARROW_THRESHOLD and col >= self._last_right_x:
            over_right = True
        if over_right:
            if self.mode == "edit":
                if delta < 0:
                    for _ in range(abs(delta)):
                        self.editor.move_up(self._last_edit_wrap_w)
                else:
                    for _ in range(delta):
                        self.editor.move_down(self._last_edit_wrap_w)
            else:
                max_row = max(0, len(self._preview_row_to_logical) - 1)
                self.preview_cursor_row = max(0, min(max_row, self.preview_cursor_row + delta))
        else:
            self._select_index(self.selected_idx + delta)

    def _handle_mouse(self, ev: MouseEvent) -> None:
        # Scroll wheel (immediate)
        if ev.button in (64, 65):
            if ev.pressed:
                delta = -1 if ev.button == 64 else 1
                self._scroll_at(ev.col, delta * (2 if self.modal.kind == "none" and self.browse_focus == "right" and self.mode == "browse" else 1))
            return

        # Edit-mode mouse drag-to-select inside editor viewport (leaves Browse drag-scroll untouched!)
        if self.mode == "edit" and self.modal.kind == "none" and self.prompt.kind == "none":
            ex, ey, ew, eh = self._edit_viewport_rect
            if ev.button == 0 and ev.pressed and ew > 0 and eh > 0 and ex <= ev.col < ex + ew and ey <= ev.row < ey + eh:
                self._edit_drag_selecting = True
                self._drag_active = False
                vrow = self.editor.scroll_top + (ev.row - ey)
                self.editor.click_at(self._last_edit_wrap_w, vrow, ev.col - ex, extend=False)
                return
            if ev.button == 32 and self._edit_drag_selecting:
                lay = self.editor.layout(self._last_edit_wrap_w)
                max_scroll = max(0, len(lay.rows) - max(1, eh))
                if ev.row < ey and self.editor.scroll_top > 0:
                    self.editor.scroll_top -= 1
                elif ev.row >= ey + eh and self.editor.scroll_top < max_scroll:
                    self.editor.scroll_top += 1
                rel_y = max(0, min(eh - 1, ev.row - ey))
                vrow = self.editor.scroll_top + rel_y
                vcol = max(0, ev.col - ex)
                self.editor.click_at(self._last_edit_wrap_w, vrow, vcol, extend=True)
                return
            if ev.button == 0 and not ev.pressed and self._edit_drag_selecting:
                self._edit_drag_selecting = False
                if self.editor.has_selection():
                    self._sync_edit_selection_clipboard(full_copy=True)
                return

        # Left-button press starts tap/drag tracking
        if ev.button == 0 and ev.pressed:
            self._drag_active = True
            self._drag_start = (ev.col, ev.row)
            self._drag_last_row = ev.row
            self._drag_moved = False
            return

        # Button-held drag motion (SGR ?1002h emits button=32 for left-drag)
        if ev.button == 32 and self._drag_active:
            dx = ev.col - self._drag_start[0]
            dy_total = ev.row - self._drag_start[1]
            if abs(dx) > 2 or abs(dy_total) > 1:
                self._drag_moved = True
            step_y = ev.row - self._drag_last_row
            if step_y != 0 and abs(dy_total) >= abs(dx):
                # Natural touch kinetic scrolling: drag finger UP -> scroll content DOWN
                self._scroll_at(self._drag_start[0], -step_y)
                self._drag_last_row = ev.row
            return

        # Left-button release completes either swipe gesture, drag scroll, or clean tap/click
        if ev.button == 0 and not ev.pressed:
            if not self._drag_active:
                return
            dx = ev.col - self._drag_start[0]
            dy = ev.row - self._drag_start[1]
            moved = self._drag_moved
            self._drag_active = False
            self._drag_moved = False

            if moved:
                # Horizontal swipe gesture (only outside modal/prompt in Browse mode)
                if (
                    self.modal.kind == "none"
                    and self.prompt.kind == "none"
                    and self.mode == "browse"
                    and abs(dx) >= 6
                    and abs(dx) > abs(dy) * 2
                ):
                    if dx > 0 and self.browse_focus == "right":
                        self.browse_focus = "left"
                        self._set_status("已右滑返回列表", "info")
                    elif dx < 0 and self.browse_focus == "left" and self.current_note() is not None:
                        self.browse_focus = "right"
                return

            # Close help on clean tap
            if self.modal.kind == "help":
                self.modal = _ModalState()
                return

            # Dispatch clean tap/click
            now = time.monotonic()
            for reg in self._click_regions:
                if reg.row == ev.row and reg.col_start <= ev.col < reg.col_end:
                    is_dbl = (
                        self._last_click_key == (reg.action, reg.payload)
                        and (now - self._last_click_ts) < DOUBLE_CLICK_SECONDS
                    )
                    self._last_click_key = (reg.action, reg.payload)
                    self._last_click_ts = now
                    self._dispatch_click(reg.action, reg.payload, is_dbl, ev.col - reg.col_start)
                    return

    def _dispatch_click(self, action: str, payload: str, is_dbl: bool, rel_col: int) -> None:
        if action == "tab":
            if payload == "folder":
                self._open_folder_manage_modal()
            elif payload in ("all", "archived", "trash"):
                self._switch_view(payload)  # type: ignore[arg-type]
        elif action == "note_item":
            if self.mode == "edit":
                self._leave_edit()
            idx = int(payload)
            self._select_index(idx)
            self.browse_focus = "left"
            if is_dbl:
                self._enter_edit()
            elif self._last_cols < NARROW_THRESHOLD:
                self.browse_focus = "right"
        elif action == "meta_folder":
            if self.mode == "edit":
                self.flush_dirty()
            self._open_folder_move_modal()
        elif action == "preview_line":
            vrow = int(payload)
            self.browse_focus = "right"
            self.preview_cursor_row = vrow
            if self._visual_anchor_line is not None:
                self._emit_osc52_only(self._visual_selected_text())
                return
            if 0 <= vrow < len(self._preview_row_to_logical):
                ll = self._preview_row_to_logical[vrow]
                if self._toggle_todo_at_logical_line(ll):
                    return
            if is_dbl:
                self._enter_edit()
        elif action == "edit_line":
            vrow = int(payload)
            self.editor.click_at(self._last_edit_wrap_w, vrow, max(0, rel_col))
        elif action == "modal_item":
            idx = int(payload)
            self.modal.selected = idx
            self._handle_modal_key(KeyEvent("enter"))
        elif action == "footer":
            if payload == "new":
                self._start_new_note()
            elif payload == "edit":
                self._enter_edit()
            elif payload == "ext_edit":
                self._request_external_edit()
            elif payload == "copy":
                if self.current_note():
                    self._copy_text(self.current_note().body, "全文")
            elif payload == "code":
                self._open_code_picker()
            elif payload == "paste":
                if self.current_note():
                    self._deliver_paste(self.current_note().body)
            elif payload == "move":
                self._open_folder_move_modal()
            elif payload == "pin":
                self._handle_browse_key(KeyEvent("char", "*"))
            elif payload == "search":
                self._handle_browse_key(KeyEvent("char", "/"))
            elif payload == "help":
                self.modal = _ModalState(kind="help")
            elif payload == "quit":
                self.shutdown_flush()
                self.quit = True
            elif payload == "done_edit":
                self._leave_edit()
            elif payload == "save":
                self.flush_dirty(announce=True)
            elif payload == "undo":
                if self.editor.undo():
                    self._set_status("已撤销", "info")
            elif payload == "back_list":
                self._visual_anchor_line = None
                self.browse_focus = "left"
            elif payload == "restore":
                self._handle_browse_key(KeyEvent("char", "u"))
            elif payload == "sel_paste":
                if self.editor.has_selection():
                    self._deliver_paste(self.editor.selected_text())
            elif payload == "sel_copy":
                if self.editor.has_selection():
                    self._copy_text(self.editor.selected_text(), "所选文本")
            elif payload == "sel_cut":
                if self.editor.has_selection():
                    sel = self.editor.selected_text()
                    self._copy_text(sel, "所选文本")
                    self.editor.delete_selection()
                    self._set_status(f"✓ 已剪切所选 ({len(sel)} 字符)", "ok")
            elif payload == "sel_del":
                if self.editor.delete_selection():
                    self._set_status("✓ 已删除所选文本（Ctrl+Z 撤销）", "ok")
            elif payload == "sel_clear":
                self.editor.clear_selection()
                self._set_status("已取消选区", "info")
            elif payload == "vis_paste":
                if self._visual_anchor_line is not None:
                    sel = self._visual_selected_text()
                    self._visual_anchor_line = None
                    self._deliver_paste(sel)
            elif payload == "vis_copy":
                if self._visual_anchor_line is not None:
                    sel = self._visual_selected_text()
                    self._visual_anchor_line = None
                    self._copy_text(sel, "所选段落")
            elif payload == "vis_del":
                self._delete_visual_selection()
            elif payload == "vis_para":
                self._expand_visual_to_paragraph()
            elif payload == "vis_clear":
                self._visual_anchor_line = None
                self._set_status("已取消选区", "info")

    # --- Rendering ---

    def render(self, cols: int, rows: int) -> RenderFrame:
        cols = max(32, cols)
        rows = max(10, rows)
        self._last_cols = cols
        self._last_rows = rows
        self._click_regions = []

        header = self._render_header(cols)
        body_rows = max(3, rows - 3)

        if cols >= NARROW_THRESHOLD:
            content_lines, cursor_pos = self._render_two_column(cols, body_rows)
        else:
            content_lines, cursor_pos = self._render_single_column(cols, body_rows)

        status_line, prompt_cursor = self._render_status_bar(cols, rows - 2)
        footer_line = self._render_footer(cols, rows - 1)

        all_lines = [header, *content_lines, status_line, footer_line]

        # Overlay modal on top if active
        if self.modal.kind != "none":
            self._overlay_modal(all_lines, cols, rows)
            cursor_pos = None

        if prompt_cursor is not None:
            return RenderFrame(lines=all_lines, cursor_visible=True, cursor_row=prompt_cursor[0], cursor_col=prompt_cursor[1])
        if cursor_pos is not None:
            return RenderFrame(lines=all_lines, cursor_visible=True, cursor_row=cursor_pos[0], cursor_col=cursor_pos[1])
        return RenderFrame(lines=all_lines, cursor_visible=False)

    def _render_header(self, cols: int) -> str:
        parts: list[str] = []
        col_cursor = 0
        narrow = cols < NARROW_THRESHOLD

        # Always keep a 1-tap close chip `[关]` at far right (width 4)
        close_plain = "[关]"
        close_w = string_width(close_plain)

        if narrow and (self.mode == "edit" or self.browse_focus == "right"):
            # Mobile/narrow Detail or Edit header: prominent back/done button on the left
            if self.mode == "edit":
                nav_lbl = "[✓ 完成]"
                nav_act = "done_edit"
                nav_style = f"{REVERSE}{FG_GREEN}{BOLD}"
            else:
                nav_lbl = "[< 列表]"
                nav_act = "back_list"
                nav_style = f"{REVERSE}{FG_BLUE}{BOLD}"
            nav_w = string_width(nav_lbl)
            self._click_regions.append(_ClickRegion(0, 0, nav_w, "footer", nav_act))
            parts.append(f"{nav_style}{nav_lbl}{RESET} ")
            col_cursor = nav_w + 1

            note = self.current_note()
            title_avail = max(4, cols - col_cursor - close_w - 8)
            mid_title = truncate_to_width(note.title if note else "备忘", title_avail)
            parts.append(f"{BOLD}{mid_title}{RESET}")
            col_cursor += string_width(mid_title)
        elif narrow:
            # Mobile/narrow List header: compact brand + all 4 clickable tabs fit even at 38 cols
            title_seg = "Notes"
            parts.append(f"{REVERSE}{BOLD}{title_seg}{RESET} ")
            col_cursor = string_width(title_seg) + 1

            tabs = [
                ("all", f"1:全({self.store.active_count()})"),
                ("folder", "2:类"),
                ("archived", "3:档"),
                ("trash", "4:删"),
            ]
            for tid, label in tabs:
                w = string_width(label)
                if col_cursor + w + 1 > cols - close_w - 1:
                    break
                self._click_regions.append(_ClickRegion(0, col_cursor, col_cursor + w, "tab", tid))
                if self.view == tid:
                    parts.append(f"{BOLD}{UNDERLINE}{FG_BLUE}{label}{RESET} ")
                else:
                    parts.append(f"{DIM}{label}{RESET} ")
                col_cursor += w + 1
        else:
            # Desktop wide header
            title_seg = " Herdr Notes "
            parts.append(f"{REVERSE}{BOLD}{title_seg}{RESET} ")
            col_cursor += string_width(title_seg) + 1

            folder_lbl = "分类"
            if self.view == "folder" and self.folder_filter:
                fname = "未分类" if self.folder_filter == UNCATEGORIZED else truncate_to_width(self.folder_filter, 8)
                folder_lbl = f"分类:{fname}"

            tabs = [
                ("all", f"1:全部({self.store.active_count()})"),
                ("folder", f"2:{folder_lbl}"),
                ("archived", f"3:归档({self.store.archived_count()})"),
                ("trash", f"4:回收站({self.store.trash_count()})"),
            ]
            for tid, label in tabs:
                w = string_width(label)
                if col_cursor + w + 2 > cols - 20:
                    break
                self._click_regions.append(_ClickRegion(0, col_cursor, col_cursor + w, "tab", tid))
                if self.view == tid:
                    parts.append(f"{BOLD}{UNDERLINE}{FG_BLUE}{label}{RESET}  ")
                else:
                    parts.append(f"{DIM}{label}{RESET}  ")
                col_cursor += w + 2

        # Right side: optional [Git] + target pane + mode pill + clickable [关]
        if self.prompt.kind == "search":
            mode_plain, mode_styled = "[搜索]", f"{BOLD}{FG_YELLOW}[搜索]{RESET}"
        elif self.mode == "edit":
            mode_plain, mode_styled = "[编辑]", f"{BOLD}{FG_GREEN}[编辑]{RESET}"
        else:
            mode_plain, mode_styled = "[浏览]", f"{BOLD}{FG_BLUE}[浏览]{RESET}"

        right_plain_parts: list[str] = []
        right_styled_parts: list[str] = []
        if not narrow and self.store.is_git_repo():
            right_plain_parts.append("[Git]")
            right_styled_parts.append(f"{FG_CYAN}[Git]{RESET}")
        if not narrow and self.context.target_pane_id:
            tgt = self.context.target_agent or self.context.target_pane_id
            tgt_txt = f"->{truncate_to_width(tgt, 14)}"
            right_plain_parts.append(tgt_txt)
            right_styled_parts.append(f"{DIM}{tgt_txt}{RESET}")
        right_plain_parts.append(mode_plain)
        right_styled_parts.append(mode_styled)
        right_plain_parts.append(close_plain)
        right_styled_parts.append(f"{DIM}{close_plain}{RESET}")

        full_right_w = string_width(" ".join(right_plain_parts))
        if cols - col_cursor - full_right_w >= 1:
            gap = cols - col_cursor - full_right_w
            close_x = cols - close_w
            self._click_regions.append(_ClickRegion(0, close_x, cols, "footer", "quit"))
            parts.append((" " * gap) + " ".join(right_styled_parts))
        elif cols - col_cursor - close_w >= 1:
            gap = cols - col_cursor - close_w
            close_x = cols - close_w
            self._click_regions.append(_ClickRegion(0, close_x, cols, "footer", "quit"))
            parts.append((" " * gap) + f"{DIM}{close_plain}{RESET}")
        else:
            parts.append(" " * max(0, cols - col_cursor))
        return "".join(parts)

    def _render_two_column(self, cols: int, body_rows: int) -> tuple[list[str], tuple[int, int] | None]:
        left_w = max(24, min(38, int(cols * 0.34)))
        right_w = max(20, cols - left_w - 3)
        self._last_left_w = left_w
        self._last_right_x = left_w + 3

        left_lines = self._render_list_pane(left_w, body_rows, x_offset=0, y_offset=1)
        right_lines, cursor_pos = self._render_detail_pane(right_w, body_rows, x_offset=left_w + 3, y_offset=1)

        combined: list[str] = []
        div_style = FG_BLUE if self.mode == "edit" or self.browse_focus == "right" else DIM
        for i in range(body_rows):
            combined.append(f"{left_lines[i]} {div_style}│{RESET} {right_lines[i]}")
        return combined, cursor_pos

    def _render_single_column(self, cols: int, body_rows: int) -> tuple[list[str], tuple[int, int] | None]:
        self._last_left_w = cols
        self._last_right_x = 0
        if self.mode == "edit" or self.browse_focus == "right":
            return self._render_detail_pane(cols, body_rows, x_offset=0, y_offset=1)
        lines = self._render_list_pane(cols, body_rows, x_offset=0, y_offset=1)
        return lines, None

    def _render_list_pane(self, width: int, height: int, x_offset: int, y_offset: int) -> list[str]:
        lines: list[str] = []

        # Sub-header row
        if self.search_query:
            hdr = fit_width(f"筛选: {self.search_query} ({len(self.notes_list)})", width)
            lines.append(f"{FG_YELLOW}{hdr}{RESET}")
        else:
            pinned_n = sum(1 for n in self.notes_list if n.pinned)
            summary = f"共 {len(self.notes_list)} 条"
            if pinned_n:
                summary += f" · 置顶 {pinned_n}"
            lines.append(f"{DIM}{fit_width(summary, width)}{RESET}")

        list_rows = max(1, height - 1)
        item_h = 2 if height >= 16 else 1
        self._last_item_h = item_h
        visible_items = max(1, list_rows // item_h)

        # Ensure selected note is visible
        if self.selected_idx < self.list_scroll:
            self.list_scroll = self.selected_idx
        elif self.selected_idx >= self.list_scroll + visible_items:
            self.list_scroll = self.selected_idx - visible_items + 1
        self.list_scroll = max(0, min(self.list_scroll, max(0, len(self.notes_list) - visible_items)))

        if not self.notes_list:
            empty_msg = "暂无匹配的备忘" if self.search_query else "暂无备忘，按 n 新建一条"
            lines.append(f"{DIM}{fit_width(empty_msg, width)}{RESET}")
            while len(lines) < height:
                lines.append(" " * width)
            return lines

        for rel_i in range(visible_items):
            idx = self.list_scroll + rel_i
            if idx >= len(self.notes_list):
                break
            note = self.notes_list[idx]
            is_sel = idx == self.selected_idx
            row_y = y_offset + len(lines)

            # Build right-side compact tag: todo progress or folder
            done, total = note.todo_progress
            badge = ""
            if total > 0:
                badge = f"[{done}/{total}✓]" if done == total else f"[{done}/{total}]"
            elif note.folder and self.view != "folder":
                badge = f"[{truncate_to_width(note.folder, 8)}]"
            elif self.view == "all" and self.store.is_note_effectively_archived(note):
                badge = "[归档]"

            prefix = "* " if note.pinned else "  "
            badge_w = string_width(badge)
            title_max = max(4, width - string_width(prefix) - (badge_w + 1 if badge else 0))
            title_fit = fit_width(note.title, title_max)
            row1_plain = f"{prefix}{title_fit}" + (f" {badge}" if badge else "")
            row1_plain = fit_width(row1_plain, width)

            self._click_regions.append(_ClickRegion(row_y, x_offset, x_offset + width, "note_item", str(idx)))

            if is_sel:
                if self.mode == "browse" and self.browse_focus == "left":
                    lines.append(f"{REVERSE}{BOLD}{row1_plain}{RESET}")
                else:
                    accent_row = fit_width(f"▌{row1_plain[1:]}", width)
                    lines.append(f"{BOLD}{FG_BLUE}{accent_row}{RESET}")
            else:
                if note.pinned:
                    p_str = f"{FG_YELLOW}{BOLD}* {RESET}"
                    rest = fit_width(title_fit + (f" {badge}" if badge else ""), width - 2)
                    lines.append(p_str + rest)
                else:
                    lines.append(row1_plain)

            if item_h == 2 and len(lines) < height:
                ts = format_relative_time(note.deleted_at if note.is_deleted else note.updated_at)
                sub = f"  {ts}  {note.snippet}" if ts and note.snippet else f"  {ts or note.snippet}"
                sub_fit = fit_width(sub, width)
                self._click_regions.append(
                    _ClickRegion(y_offset + len(lines), x_offset, x_offset + width, "note_item", str(idx))
                )
                if is_sel and self.mode == "browse" and self.browse_focus == "left":
                    lines.append(f"{REVERSE}{DIM}{sub_fit}{RESET}")
                else:
                    lines.append(f"{DIM}{sub_fit}{RESET}")

        while len(lines) < height:
            lines.append(" " * width)
        return lines[:height]

    def _render_detail_pane(
        self,
        width: int,
        height: int,
        x_offset: int,
        y_offset: int,
    ) -> tuple[list[str], tuple[int, int] | None]:
        note = self.current_note()
        if note is None:
            lines = [f"{DIM}{fit_width('按 n 新建备忘，按 ? 查看全部快捷键', width)}{RESET}"]
            while len(lines) < height:
                lines.append(" " * width)
            return lines[:height], None

        # Row 0: Meta bar
        folder_label = f"[分类: {note.folder or '未分类'}]"
        f_w = string_width(folder_label)
        self._click_regions.append(_ClickRegion(y_offset, x_offset, x_offset + min(f_w, width), "meta_folder"))

        flags: list[str] = []
        if note.pinned:
            flags.append("置顶")
        if self.store.is_note_effectively_archived(note):
            flags.append("归档")
        if note.is_deleted:
            flags.append("回收站")
        flag_str = (" · " + "/".join(flags)) if flags else ""

        if self.mode == "edit":
            save_str = "● 编辑中" if self.editor.dirty else "✓ 已保存"
            char_cnt = len(self.editor.text)
        else:
            save_str = format_relative_time(note.updated_at)
            char_cnt = len(note.body)
        right_meta = f"{char_cnt}字 · {save_str}"

        left_meta = folder_label + flag_str
        avail_left = max(8, width - string_width(right_meta) - 1)
        left_meta_fit = fit_width(left_meta, avail_left)
        right_meta_fit = fit_width(right_meta, width - string_width(left_meta_fit))
        meta_line = f"{FG_CYAN}{left_meta_fit}{RESET}{DIM}{right_meta_fit}{RESET}"

        # Row 1: Subtle separator
        sep_line = f"{DIM}{'─' * width}{RESET}"

        vp_rows = max(1, height - 2)
        self._last_edit_vp_rows = vp_rows

        if self.mode == "edit":
            # Reserve 1 column on right margin so hardware cursor at EOL stays cleanly inside pane
            wrap_w = max(8, width - 1)
            self._last_edit_wrap_w = wrap_w
            self._edit_viewport_rect = (x_offset, y_offset + 2, width, vp_rows)
            lay = self.editor.layout(wrap_w)
            self.editor.ensure_cursor_visible(lay, vp_rows)
            sel_rng = self.editor.selection_range()

            body_lines: list[str] = []
            for row_i in range(vp_rows):
                vrow_idx = self.editor.scroll_top + row_i
                screen_y = y_offset + 2 + row_i
                self._click_regions.append(_ClickRegion(screen_y, x_offset, x_offset + width, "edit_line", str(vrow_idx)))
                if vrow_idx < len(lay.rows):
                    body_lines.append(self._render_edit_row(lay.rows[vrow_idx], width, sel_rng))
                else:
                    body_lines.append(" " * width)

            cur_y = y_offset + 2 + (lay.cursor_row - self.editor.scroll_top)
            cur_x = x_offset + min(lay.cursor_col, width - 1)
            # Terminal cursor coordinates are 1-based
            return [meta_line, sep_line, *body_lines], (cur_y + 1, cur_x + 1)

        self._edit_viewport_rect = (0, 0, 0, 0)

        # Browse preview mode (with lightweight Markdown coloring + interactive Todo lines)
        wrap_w = max(8, width - 2)  # 2-col left gutter for preview cursor / marker
        lay = wrap_lines_with_cursor(note.body, wrap_w, 0)
        self._preview_row_to_logical = [r.logical_line for r in lay.rows]

        # Clamp preview cursor & scroll
        max_row = max(0, len(lay.rows) - 1)
        self.preview_cursor_row = max(0, min(self.preview_cursor_row, max_row))
        if self.preview_cursor_row < self.preview_scroll:
            self.preview_scroll = self.preview_cursor_row
        elif self.preview_cursor_row >= self.preview_scroll + vp_rows:
            self.preview_scroll = self.preview_cursor_row - vp_rows + 1
        self.preview_scroll = max(0, min(self.preview_scroll, max(0, len(lay.rows) - vp_rows)))

        # Precompute fenced-code state per logical line
        logical_lines = note.body.splitlines() or [""]
        in_code_line: list[bool] = []
        in_fence = False
        for ln in logical_lines:
            if _FENCE_RE.match(ln):
                in_code_line.append(True)
                in_fence = not in_fence
            else:
                in_code_line.append(in_fence)

        vis_rng = self._visual_line_range()
        body_lines = []
        for row_i in range(vp_rows):
            vrow_idx = self.preview_scroll + row_i
            screen_y = y_offset + 2 + row_i
            if vrow_idx < len(lay.rows):
                wrow = lay.rows[vrow_idx]
                ll_idx = wrow.logical_line
                orig_line = logical_lines[ll_idx] if ll_idx < len(logical_lines) else ""
                is_cur = self.browse_focus == "right" and vrow_idx == self.preview_cursor_row
                is_vis = vis_rng is not None and vis_rng[0] <= ll_idx <= vis_rng[1]
                self._click_regions.append(
                    _ClickRegion(screen_y, x_offset, x_offset + width, "preview_line", str(vrow_idx))
                )
                if is_vis:
                    gutter = f"{FG_YELLOW}{BOLD}▌ {RESET}"
                    body_lines.append(f"{gutter}{REVERSE}{fit_width(wrow.text, wrap_w, ellipsis='')}{RESET}")
                elif is_cur:
                    gutter = f"{FG_BLUE}{BOLD}▸ {RESET}"
                    body_lines.append(f"{gutter}{REVERSE}{fit_width(wrow.text, wrap_w, ellipsis='')}{RESET}")
                else:
                    styled = self._style_preview_line(wrow.text, orig_line, ll_idx < len(in_code_line) and in_code_line[ll_idx], wrap_w)
                    body_lines.append(f"  {styled}")
            else:
                body_lines.append(" " * width)

        return [meta_line, sep_line, *body_lines], None

    def _render_edit_row(self, row: WrappedRow, width: int, sel: tuple[int, int] | None) -> str:
        """Render one wrapped edit row with exact `width` display columns and optional selection highlight."""
        if sel is None:
            return fit_width(row.text, width, ellipsis="")
        s0, s1 = sel
        if s1 <= row.start_idx or s0 > row.end_idx:
            return fit_width(row.text, width, ellipsis="")
        if s0 == row.end_idx and s1 > row.end_idx:
            base = sanitize_line(row.text)
            bw = string_width(base)
            if bw < width:
                return f"{base}{REVERSE} {RESET}{' ' * (width - bw - 1)}"
            return fit_width(row.text, width, ellipsis="")

        ov_start = max(s0, row.start_idx)
        ov_end = min(s1, row.end_idx)
        pre = sanitize_line(self.editor.text[row.start_idx : ov_start])
        mid = sanitize_line(self.editor.text[ov_start : ov_end])
        post = sanitize_line(self.editor.text[ov_end : row.end_idx])
        used = string_width(pre) + string_width(mid) + string_width(post)
        nl_mark = ""
        if (
            s1 > row.end_idx
            and row.end_idx < len(self.editor.text)
            and self.editor.text[row.end_idx] == "\n"
            and used < width
        ):
            nl_mark = " "
            used += 1
        pad = max(0, width - used)
        if not mid and not nl_mark:
            return fit_width(row.text, width, ellipsis="")
        return f"{pre}{REVERSE}{mid}{nl_mark}{RESET}{post}{' ' * pad}"

    def _style_preview_line(self, visual_text: str, orig_line: str, is_code: bool, width: int) -> str:
        padded = fit_width(visual_text, width, ellipsis="")
        if is_code:
            return f"{FG_CYAN}{padded}{RESET}"
        if _HEADING_RE.match(orig_line):
            return f"{BOLD}{FG_BLUE}{padded}{RESET}"
        m_todo = _TODO_CHECK_RE.match(orig_line)
        if m_todo:
            if m_todo.group(2).lower() == "x":
                return f"{FG_GREEN}{DIM}{padded}{RESET}"
            return f"{FG_YELLOW}{padded}{RESET}"
        if _QUOTE_RE.match(orig_line):
            return f"{DIM}{padded}{RESET}"
        return padded

    def _render_status_bar(self, cols: int, row_y: int) -> tuple[str, tuple[int, int] | None]:
        p = self.prompt
        if p.kind != "none":
            if p.kind in ("confirm_send", "confirm_hard_delete", "confirm_empty_trash"):
                txt = fit_width(f" {p.label}", cols)
                return f"{REVERSE}{FG_YELLOW}{BOLD}{txt}{RESET}", None
            prefix = f" {p.label}"
            pw = string_width(prefix)
            avail = max(4, cols - pw - 1)
            # Scroll input horizontally if needed
            before = p.value[: p.cursor]
            before_w = string_width(before)
            visible_val = p.value
            cur_offset = before_w
            if before_w > avail - 1:
                # Trim from left until cursor fits
                trimmed = p.value
                while string_width(trimmed[: p.cursor - (len(p.value) - len(trimmed))]) > avail - 1 and trimmed:
                    trimmed = trimmed[1:]
                visible_val = trimmed
                cur_offset = string_width(trimmed[: p.cursor - (len(p.value) - len(trimmed))])
            line_txt = fit_width(prefix + visible_val, cols)
            return f"{REVERSE}{line_txt}{RESET}", (row_y + 1, min(cols, pw + cur_offset + 1))

        if self.status_msg:
            tone_code = {
                "ok": FG_GREEN,
                "warn": FG_YELLOW,
                "err": FG_RED,
                "info": DIM,
            }[self.status_tone]
            return f"{tone_code}{fit_width(' ' + self.status_msg, cols)}{RESET}", None

        # Idle subtle hint showing notes_dir or quick tip
        hint = " 提示: p 填入Agent · c 提取代码块 · m 整理分类 · S Git同步 · ? 帮助"
        return f"{DIM}{fit_width(hint, cols)}{RESET}", None

    def _render_footer(self, cols: int, row_y: int) -> str:
        ed = self.editor_label
        narrow = cols < NARROW_THRESHOLD

        if self.mode == "edit" and self.editor.has_selection():
            chips = [
                ("sel_paste", "Ctrl+P 填入"),
                ("sel_copy", "Ctrl+C 复制"),
                ("sel_cut", "Ctrl+X 剪切"),
                ("sel_del", "Del 删除"),
                ("sel_clear", "Esc 取消"),
            ]
        elif self.mode == "browse" and self._visual_anchor_line is not None:
            chips = [
                ("vis_paste", "p 填入所选"),
                ("vis_copy", "y 复制所选"),
                ("vis_del", "d 删除所选"),
                ("vis_para", "v 选整段"),
                ("vis_clear", "Esc 取消"),
            ]
        elif self.mode == "edit":
            if narrow:
                chips = [
                    ("done_edit", "Esc 完成"),
                    ("ext_edit", f"Ctrl+G {ed}"),
                    ("undo", "Ctrl+Z 撤销"),
                    ("save", "Ctrl+S 保存"),
                ]
            else:
                chips = [
                    ("done_edit", "Esc 完成"),
                    ("save", "Ctrl+S 保存"),
                    ("ext_edit", f"Ctrl+G {ed}"),
                    ("undo", "Ctrl+Z 撤销"),
                    ("", "Tab 缩进"),
                    ("quit", "Ctrl+Q 退出"),
                ]
        elif self.view == "trash":
            if narrow:
                chips = [
                    ("restore", "u 恢复"),
                    ("", "d 删"),
                    ("", "D 清空"),
                    ("quit", "q 退出"),
                ]
            else:
                chips = [
                    ("restore", "u 恢复"),
                    ("", "d 彻底删除"),
                    ("", "D 清空回收站"),
                    ("help", "? 帮助"),
                    ("quit", "q 退出"),
                ]
        elif self.browse_focus == "right":
            if narrow:
                chips = [
                    ("back_list", "< 列表"),
                    ("edit", "i 编辑"),
                    ("ext_edit", f"e {ed}"),
                    ("copy", "y 复制"),
                    ("paste", "p 填入"),
                    ("code", "c 代码"),
                    ("move", "m 分类"),
                ]
            else:
                chips = [
                    ("", "Space 勾选待办"),
                    ("edit", "i 编辑"),
                    ("ext_edit", f"e {ed}"),
                    ("copy", "y 复制"),
                    ("code", "c 代码块"),
                    ("paste", "p 填入Agent"),
                    ("back_list", "h 返回列表"),
                    ("quit", "q 退出"),
                ]
        else:
            if narrow:
                chips = [
                    ("new", "n 新建"),
                    ("search", "/ 搜索"),
                    ("move", "m 分类"),
                    ("pin", "* 置顶"),
                    ("help", "? 帮助"),
                    ("quit", "q 退出"),
                ]
            else:
                chips = [
                    ("new", "n 新建"),
                    ("edit", "i 编辑"),
                    ("ext_edit", f"e {ed}"),
                    ("copy", "y 复制"),
                    ("code", "c 代码块"),
                    ("paste", "p 填入"),
                    ("move", "m 分类"),
                    ("pin", "* 置顶"),
                    ("search", "/ 搜索"),
                    ("help", "? 帮助"),
                    ("quit", "q 退出"),
                ]

        sep_w = 1 if narrow else 2
        sep_str = " " * sep_w
        parts: list[str] = [" "]
        col_x = 1
        for action, label in chips:
            w = string_width(label)
            if col_x + w > cols:
                break
            if action:
                self._click_regions.append(_ClickRegion(row_y, col_x, col_x + w, "footer", action))
            if " " in label:
                kpart, rest = label.split(" ", 1)
                parts.append(f"{BOLD}{FG_BLUE}{kpart}{RESET}{DIM} {rest}{RESET}")
            else:
                parts.append(f"{DIM}{label}{RESET}")
            col_x += w
            if col_x + sep_w <= cols:
                parts.append(sep_str)
                col_x += sep_w
        if col_x < cols:
            parts.append(" " * (cols - col_x))
        return "".join(parts)

    def _overlay_modal(self, all_lines: list[str], cols: int, rows: int) -> None:
        m = self.modal
        self._click_regions = []  # Modal captures all clicks
        ed = self.editor_label

        if m.kind == "help":
            title = " 快捷键与手势 (点击/Esc关闭) "
            if cols < 64:
                content = [
                    "n 新建  i 行内编辑  e " + ed,
                    "/ 搜索  * 置顶      m 移入分类",
                    "f 分类  a 归档      d 删/u 恢复",
                    "y 复制  c 代码块    p 填入Agent",
                    "P 发送  S Git同步   Space 勾选待办",
                    "手势: 上下拖拽滚动 / 右滑返回列表",
                    "编辑: Esc 保存回列表  Ctrl+G " + ed,
                ]
                box_w = min(cols - 2, 42)
            else:
                content = [
                    "【浏览与整理】",
                    f"  n 新建备忘        i / Enter 行内编辑    e 外部编辑器 ({ed})",
                    "  / 实时搜索        * 或 t 置顶/取消      m 移入文件夹 / 新建分类",
                    "  f 文件夹管理      a 归档 / 取消归档     d 移入回收站 (u 恢复)",
                    "  1-4 切视图        l / Tab 进右侧预览    Space / 点击勾选 - [ ] 待办",
                    "【复制与 Agent 联动】",
                    "  y 复制全文 (OSC 52 + 本地剪贴板)        c 提取/选择代码块复制",
                    "  p 填入当前 Agent/终端输入框 (不回车)    P 直接发送给 Agent 执行",
                    "【编辑、手势与多机同步】",
                    f"  Esc 自动保存回列表  Ctrl+S 立即保存     Ctrl+G 切换外部 {ed}",
                    "  上下拖拽/滚轮滚动   右滑返回列表        S 目录级 Git 多机同步",
                ]
                box_w = min(cols - 4, 72)
            box_h = min(rows - 2, len(content) + 4)
            self._draw_box(all_lines, cols, rows, box_w, box_h, title, [(c, False, -1) for c in content], "")
            return

        if m.kind == "folder_move":
            title = " 移动当前笔记到文件夹 "
            footer = "Enter 确认  + 新建文件夹  Esc 取消"
        elif m.kind == "folder_manage":
            title = " 文件夹筛选与整理 "
            footer = "Enter 进入  + 新建  r 重命名  a 归档  d 删除(保留笔记)  Esc 关"
        else:  # code_picker
            title = " 选择要复制或填入的代码块 "
            footer = "Enter/y 复制  p 直接填入Agent  1-9 快选  Esc 取消"

        inner_rows = [(lbl, idx == m.selected, idx) for idx, (_, lbl) in enumerate(m.items)]
        box_w = min(cols - 4, max(44, min(72, cols - 8)))
        box_h = min(rows - 2, max(6, len(inner_rows) + 4))
        self._draw_box(all_lines, cols, rows, box_w, box_h, title, inner_rows, footer)

    def _draw_box(
        self,
        all_lines: list[str],
        cols: int,
        rows: int,
        box_w: int,
        box_h: int,
        title: str,
        entries: list[tuple[str, bool, int]],
        footer: str,
    ) -> None:
        inner_w = max(10, box_w - 4)
        top_y = max(1, (rows - box_h) // 2)
        left_x = max(1, (cols - box_w) // 2)

        def _place(y: int, content: str) -> None:
            if 0 <= y < len(all_lines):
                pad_r = max(0, cols - left_x - box_w)
                all_lines[y] = (" " * left_x) + content + (" " * pad_r)

        # Top border
        t_clean = truncate_to_width(title, max(4, box_w - 4))
        t_w = string_width(t_clean)
        dashes = max(0, box_w - 2 - t_w)
        dl = dashes // 2
        dr = dashes - dl
        _place(top_y, f"{FG_BLUE}{BOLD}┌{'─' * dl}{t_clean}{'─' * dr}┐{RESET}")

        avail = max(1, box_h - (3 if footer else 2))
        sel_pos = next((i for i, (_, is_sel, _) in enumerate(entries) if is_sel), 0)
        scroll = max(0, sel_pos - avail + 1)

        for i in range(avail):
            idx = scroll + i
            y = top_y + 1 + i
            if idx < len(entries):
                txt, is_sel, item_idx = entries[idx]
                line_fit = fit_width(txt, inner_w)
                if item_idx >= 0:
                    self._click_regions.append(
                        _ClickRegion(y, left_x + 2, left_x + 2 + inner_w, "modal_item", str(item_idx))
                    )
                if is_sel:
                    _place(y, f"{FG_BLUE}│{RESET} {REVERSE}{BOLD}{line_fit}{RESET} {FG_BLUE}│{RESET}")
                else:
                    _place(y, f"{FG_BLUE}│{RESET} {line_fit} {FG_BLUE}│{RESET}")
            else:
                _place(y, f"{FG_BLUE}│{RESET} {' ' * inner_w} {FG_BLUE}│{RESET}")

        if footer:
            f_fit = fit_width(footer, inner_w)
            _place(top_y + 1 + avail, f"{FG_BLUE}│{RESET} {DIM}{f_fit}{RESET} {FG_BLUE}│{RESET}")
            _place(top_y + 2 + avail, f"{FG_BLUE}└{'─' * (box_w - 2)}┘{RESET}")
        else:
            _place(top_y + 1 + avail, f"{FG_BLUE}└{'─' * (box_w - 2)}┘{RESET}")
