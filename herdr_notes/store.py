"""Markdown + frontmatter persistence, organization, search, and optional Git sync."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import uuid

UNCATEGORIZED = "__uncategorized__"

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
_TODO_LINE_RE = re.compile(r"^(\s*[-*]\s*)\[([ xX])\](\s.*)$")
_TODO_BARE_RE = re.compile(r"^(\s*[-*]\s*)\[([ xX])\](\s*)$")
_FENCE_OPEN_RE = re.compile(r"^\s*```([A-Za-z0-9_+-]*)\s*$")
_FENCE_CLOSE_RE = re.compile(r"^\s*```\s*$")
_TITLE_PREFIX_RE = re.compile(r"^(?:#{1,6}\s+|[-*+]\s+\[[ xX]\]\s+|[-*+]\s+|>\s+|\d+\.\s+)+")

WELCOME_NOTE_BODY = """# 欢迎使用 Herdr Notes

你的 Herdr 轻量 TUI 备忘录：随手记 Prompt、待办任务和常用命令。

## 快速上手
- [ ] 按 `n` 新建笔记，输入即自动保存
- [ ] 按 `l` 切到右侧预览，用 `Space` 或鼠标直接勾选待办
- [ ] 按 `p` 将笔记直接填入当前 Agent 输入框（不回车）
- [ ] 按 `c` 提取下方代码块一键复制，按 `m` 整理到文件夹

```text
请帮我审查当前分支的代码变更，重点关注边界条件、并发安全与测试覆盖率，先给出改动清单再提修改建议。
```

提示：按 `e` 可随时用外部 `$EDITOR` (Vim) 编辑，按 `?` 查看全部快捷键，按 `S` 支持目录级 Git 多机同步。
"""


def now_iso() -> str:
    """Return local timezone-aware ISO-8601 timestamp."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_iso(ts: str) -> datetime:
    """Parse an ISO-8601 timestamp safely, returning epoch on failure."""
    if not ts:
        return datetime.fromtimestamp(0, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return datetime.fromtimestamp(0, tz=timezone.utc)


def format_relative_time(ts: str, now: datetime | None = None) -> str:
    """Human-friendly concise Chinese relative timestamp for list display."""
    dt = parse_iso(ts)
    if dt.year <= 1971:
        return ""
    ref = now or datetime.now().astimezone()
    delta = ref - dt
    secs = int(delta.total_seconds())
    if secs < 60:
        return "刚刚"
    if secs < 3600:
        return f"{secs // 60}m前"
    if secs < 86400:
        return f"{secs // 3600}h前"
    if secs < 7 * 86400:
        return f"{secs // 86400}d前"
    local_dt = dt.astimezone(ref.tzinfo)
    if local_dt.year == ref.year:
        return local_dt.strftime("%m-%d")
    return local_dt.strftime("%y-%m-%d")


def generate_note_id() -> str:
    """Generate a chronological, cross-machine collision-free note ID."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = uuid.uuid4().hex[:4]
    return f"n-{stamp}-{suffix}"


def load_plugin_config(
    env: dict[str, str] | None = None,
) -> dict[str, object]:
    """Load optional plugin config.json from HERDR_PLUGIN_CONFIG_DIR or default Herdr path."""
    e = env if env is not None else os.environ
    config_dir = (e.get("HERDR_PLUGIN_CONFIG_DIR") or "").strip()
    if config_dir:
        cfg_file = Path(os.path.expanduser(config_dir)) / "config.json"
    else:
        cfg_file = Path.home() / ".config" / "herdr" / "plugins" / "config" / "notes" / "config.json"

    if not cfg_file.is_file():
        return {}
    try:
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def resolve_notes_dir(
    env: dict[str, str] | None = None,
) -> Path:
    """Resolve the notes storage directory from env, plugin config, or plugin state."""
    e = env if env is not None else os.environ
    explicit = (e.get("HERDR_NOTES_DIR") or "").strip()
    if explicit:
        return Path(os.path.expanduser(explicit))

    cfg = load_plugin_config(e)
    raw_dir = cfg.get("notes_dir")
    if isinstance(raw_dir, str) and raw_dir.strip():
        return Path(os.path.expanduser(raw_dir.strip()))

    state_dir = (e.get("HERDR_PLUGIN_STATE_DIR") or "").strip()
    if state_dir:
        return Path(state_dir) / "notes"

    return Path.home() / ".local" / "share" / "herdr-notes" / "notes"


@dataclass(frozen=True)
class CodeBlock:
    """A fenced Markdown code block extracted from a note body."""

    index: int
    lang: str
    content: str
    preview: str
    start_line: int
    line_count: int


def todo_stats(body: str) -> tuple[int, int]:
    """Return (done_count, total_count) for Markdown checkbox lines in `body`."""
    done = 0
    total = 0
    for line in body.splitlines():
        m = _TODO_LINE_RE.match(line) or _TODO_BARE_RE.match(line)
        if m:
            total += 1
            if m.group(2).lower() == "x":
                done += 1
    return done, total


def toggle_todo_line(body: str, line_index: int) -> tuple[str, bool]:
    """Flip `- [ ]` <-> `- [x]` on `line_index` (0-based). Returns (new_body, changed)."""
    lines = body.splitlines(keepends=True)
    if line_index < 0 or line_index >= len(lines):
        return body, False
    raw = lines[line_index]
    ending = ""
    if raw.endswith("\r\n"):
        content, ending = raw[:-2], "\r\n"
    elif raw.endswith("\n"):
        content, ending = raw[:-1], "\n"
    else:
        content = raw

    m = _TODO_LINE_RE.match(content) or _TODO_BARE_RE.match(content)
    if not m:
        return body, False
    new_mark = " " if m.group(2).lower() == "x" else "x"
    lines[line_index] = f"{m.group(1)}[{new_mark}]{m.group(3)}{ending}"
    return "".join(lines), True


def extract_code_blocks(body: str) -> list[CodeBlock]:
    """Extract all fenced ``` code blocks from a Markdown note body."""
    blocks: list[CodeBlock] = []
    lines = body.splitlines()
    in_fence = False
    lang = ""
    start_line = 0
    buf: list[str] = []

    for i, line in enumerate(lines):
        if not in_fence:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                in_fence = True
                lang = m.group(1).strip() or "text"
                start_line = i
                buf = []
        else:
            if _FENCE_CLOSE_RE.match(line):
                content = "\n".join(buf)
                preview_line = next((ln.strip() for ln in buf if ln.strip()), "(空代码块)")
                blocks.append(
                    CodeBlock(
                        index=len(blocks),
                        lang=lang,
                        content=content,
                        preview=preview_line,
                        start_line=start_line,
                        line_count=len(buf),
                    )
                )
                in_fence = False
                buf = []
            else:
                buf.append(line)
    return blocks


def derive_title_and_snippet(body: str) -> tuple[str, str]:
    """Derive human-readable title and preview snippet from the first two meaningful lines."""
    meaningful: list[str] = []
    for raw in body.splitlines():
        s = raw.strip()
        if not s or s.startswith("```") or s in ("---", "***", "___"):
            continue
        cleaned = _TITLE_PREFIX_RE.sub("", s).replace("`", "").strip()
        if cleaned:
            meaningful.append(cleaned)
        if len(meaningful) >= 2:
            break
    title = meaningful[0] if meaningful else "无标题备忘"
    snippet = meaningful[1] if len(meaningful) >= 2 else ""
    return title, snippet


@dataclass
class Note:
    """In-memory representation of a single Markdown note."""

    id: str
    body: str = ""
    folder: str = ""
    pinned: bool = False
    archived: bool = False
    deleted_at: str = ""
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    filename: str = ""

    def __post_init__(self) -> None:
        if not self.filename:
            self.filename = f"{self.id}.md"

    @property
    def is_deleted(self) -> bool:
        return bool(self.deleted_at)

    @property
    def title(self) -> str:
        return derive_title_and_snippet(self.body)[0]

    @property
    def snippet(self) -> str:
        return derive_title_and_snippet(self.body)[1]

    @property
    def todo_progress(self) -> tuple[int, int]:
        return todo_stats(self.body)

    @property
    def code_blocks(self) -> list[CodeBlock]:
        return extract_code_blocks(self.body)

    def to_markdown(self) -> str:
        """Serialize note with deterministic YAML-like frontmatter."""
        safe_folder = self.folder.replace("\r", " ").replace("\n", " ").strip()
        lines = [
            "---",
            f"id: {self.id}",
            f"folder: {safe_folder}",
            f"pinned: {'true' if self.pinned else 'false'}",
            f"archived: {'true' if self.archived else 'false'}",
            f"deleted_at: {self.deleted_at}",
            f"created_at: {self.created_at}",
            f"updated_at: {self.updated_at}",
            "---",
            "",
        ]
        header = "\n".join(lines)
        return header + self.body

    @classmethod
    def from_markdown(cls, raw: str, path: Path) -> Note:
        """Parse a `.md` file with or without frontmatter."""
        m = _FRONTMATTER_RE.match(raw)
        stat_ts = ""
        try:
            mtime = path.stat().st_mtime
            stat_ts = datetime.fromtimestamp(mtime).astimezone().isoformat(timespec="seconds")
        except OSError:
            stat_ts = now_iso()

        if not m:
            stem = path.stem or generate_note_id()
            return cls(
                id=stem,
                body=raw,
                folder="",
                pinned=False,
                archived=False,
                deleted_at="",
                created_at=stat_ts,
                updated_at=stat_ts,
                filename=path.name,
            )

        meta_block = m.group(1)
        body = raw[m.end() :]
        meta: dict[str, str] = {}
        for line in meta_block.splitlines():
            if ":" not in line:
                continue
            key, val = line.split(":", 1)
            meta[key.strip().lower()] = val.strip()

        note_id = meta.get("id") or path.stem or generate_note_id()
        folder = meta.get("folder", "")
        if len(folder) >= 2 and folder[0] == folder[-1] and folder[0] in ("'", '"'):
            folder = folder[1:-1]
        pinned = meta.get("pinned", "false").lower() in ("true", "1", "yes")
        archived = meta.get("archived", "false").lower() in ("true", "1", "yes")
        deleted_at = meta.get("deleted_at", "")
        created_at = meta.get("created_at") or stat_ts
        updated_at = meta.get("updated_at") or created_at
        return cls(
            id=note_id,
            body=body,
            folder=folder,
            pinned=pinned,
            archived=archived,
            deleted_at=deleted_at,
            created_at=created_at,
            updated_at=updated_at,
            filename=path.name,
        )


@dataclass
class FolderEntry:
    """Persisted folder metadata with computed note counts."""

    name: str
    archived: bool = False
    count: int = 0


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via sibling temporary file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class NoteStore:
    """Filesystem-backed Markdown note store with folders, pin, archive, trash, and search."""

    def __init__(self, notes_dir: Path, seed_if_empty: bool = True) -> None:
        self.notes_dir = Path(notes_dir)
        self.notes_dir.mkdir(parents=True, exist_ok=True)
        self._folders_file = self.notes_dir / ".folders.json"
        self._seed_marker = self.notes_dir / ".seeded"
        self.notes: dict[str, Note] = {}
        self._folder_meta: dict[str, bool] = {}  # folder_name -> archived
        self.reload()
        if seed_if_empty and not self.notes and not self._seed_marker.exists():
            self._seed_welcome()

    def _seed_welcome(self) -> None:
        self.create_folder("入门")
        self.create_note(body=WELCOME_NOTE_BODY, folder="入门", pinned=True)
        try:
            _atomic_write_text(self._seed_marker, now_iso() + "\n")
        except OSError:
            pass

    def reload(self) -> None:
        """Reload all notes and folder metadata from disk."""
        self.notes_dir.mkdir(parents=True, exist_ok=True)
        self._load_folders()
        loaded: dict[str, Note] = {}
        for path in sorted(self.notes_dir.glob("*.md")):
            if path.name.startswith("."):
                continue
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            note = Note.from_markdown(raw, path)
            loaded[note.id] = note
            if note.folder and note.folder not in self._folder_meta:
                self._folder_meta[note.folder] = False
        self.notes = loaded

    def _load_folders(self) -> None:
        self._folder_meta = {}
        if not self._folders_file.is_file():
            return
        try:
            data = json.loads(self._folders_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    name = item["name"].strip()
                    if name:
                        self._folder_meta[name] = bool(item.get("archived", False))

    def _save_folders(self) -> None:
        payload = [
            {"name": name, "archived": archived}
            for name, archived in sorted(self._folder_meta.items(), key=lambda kv: kv[0].lower())
        ]
        _atomic_write_text(self._folders_file, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    def note_path(self, note: Note) -> Path:
        return self.notes_dir / (note.filename or f"{note.id}.md")

    def save_note(self, note: Note, touch_updated: bool = True) -> None:
        """Persist a single note atomically."""
        if touch_updated:
            note.updated_at = now_iso()
        if note.folder and note.folder not in self._folder_meta:
            self._folder_meta[note.folder] = False
            self._save_folders()
        self.notes[note.id] = note
        _atomic_write_text(self.note_path(note), note.to_markdown())

    def create_note(
        self,
        body: str = "",
        folder: str = "",
        pinned: bool = False,
        persist: bool = True,
    ) -> Note:
        """Create a new note and optionally write it to disk immediately."""
        ts = now_iso()
        note = Note(
            id=generate_note_id(),
            body=body,
            folder=folder.strip(),
            pinned=pinned,
            archived=False,
            deleted_at="",
            created_at=ts,
            updated_at=ts,
        )
        self.notes[note.id] = note
        if persist:
            self.save_note(note, touch_updated=False)
        return note

    def get(self, note_id: str) -> Note | None:
        return self.notes.get(note_id)

    def is_folder_archived(self, folder_name: str) -> bool:
        return bool(folder_name and self._folder_meta.get(folder_name, False))

    def is_note_effectively_archived(self, note: Note) -> bool:
        return note.archived or self.is_folder_archived(note.folder)

    def toggle_pin(self, note_id: str) -> Note | None:
        note = self.notes.get(note_id)
        if not note or note.is_deleted:
            return None
        note.pinned = not note.pinned
        self.save_note(note, touch_updated=False)
        return note

    def toggle_archive(self, note_id: str) -> Note | None:
        note = self.notes.get(note_id)
        if not note or note.is_deleted:
            return None
        if self.is_note_effectively_archived(note):
            note.archived = False
            # If the folder itself was archived, also unarchive note by moving or unarchiving?
            # Keep folder intact; if folder is archived, unarchive the folder only if user explicitly unarchives folder,
            # or detach note from archived folder? Better: if note.archived was False (archived via folder), move note to "" or unarchive folder?
            # Simplest & least surprising: if folder was archived and note.archived was False, unarchive folder if needed? No, move note out to "" only?
            # Actually: unarchiving a note from an archived folder sets note.archived=False and clears folder if folder is archived so it reliably returns to Active.
            if self.is_folder_archived(note.folder):
                note.folder = ""
        else:
            note.archived = True
            note.pinned = False
        self.save_note(note, touch_updated=False)
        return note

    def move_to_folder(self, note_id: str, folder: str) -> Note | None:
        note = self.notes.get(note_id)
        if not note or note.is_deleted:
            return None
        clean = folder.strip()
        if clean == UNCATEGORIZED:
            clean = ""
        note.folder = clean
        if clean and clean not in self._folder_meta:
            self._folder_meta[clean] = False
            self._save_folders()
        self.save_note(note, touch_updated=False)
        return note

    def soft_delete(self, note_id: str) -> Note | None:
        note = self.notes.get(note_id)
        if not note:
            return None
        note.deleted_at = now_iso()
        note.pinned = False
        self.save_note(note, touch_updated=False)
        return note

    def restore(self, note_id: str) -> Note | None:
        note = self.notes.get(note_id)
        if not note or not note.is_deleted:
            return None
        note.deleted_at = ""
        self.save_note(note, touch_updated=False)
        return note

    def hard_delete(self, note_id: str) -> bool:
        note = self.notes.pop(note_id, None)
        if not note:
            return False
        path = self.note_path(note)
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass
        return True

    def discard_ephemeral(self, note_id: str) -> None:
        """Delete a brand-new blank note without sending it to Trash."""
        self.hard_delete(note_id)

    def empty_trash(self) -> int:
        deleted_ids = [nid for nid, n in self.notes.items() if n.is_deleted]
        for nid in deleted_ids:
            self.hard_delete(nid)
        return len(deleted_ids)

    # --- Folder management ---

    def list_folders(self) -> list[FolderEntry]:
        counts: dict[str, int] = {}
        for note in self.notes.values():
            if note.is_deleted:
                continue
            if note.folder:
                counts[note.folder] = counts.get(note.folder, 0) + 1
                if note.folder not in self._folder_meta:
                    self._folder_meta[note.folder] = False
        entries = [
            FolderEntry(name=name, archived=archived, count=counts.get(name, 0))
            for name, archived in sorted(self._folder_meta.items(), key=lambda kv: (kv[1], kv[0].lower()))
        ]
        return entries

    def uncategorized_count(self) -> int:
        return sum(
            1
            for n in self.notes.values()
            if not n.is_deleted and not n.archived and not n.folder
        )

    def active_count(self) -> int:
        return sum(
            1
            for n in self.notes.values()
            if not n.is_deleted and not self.is_note_effectively_archived(n)
        )

    def archived_count(self) -> int:
        return sum(
            1
            for n in self.notes.values()
            if not n.is_deleted and self.is_note_effectively_archived(n)
        )

    def trash_count(self) -> int:
        return sum(1 for n in self.notes.values() if n.is_deleted)

    def create_folder(self, name: str) -> str | None:
        clean = name.replace("\r", " ").replace("\n", " ").strip()
        if not clean or clean == UNCATEGORIZED:
            return None
        if clean not in self._folder_meta:
            self._folder_meta[clean] = False
            self._save_folders()
        return clean

    def rename_folder(self, old_name: str, new_name: str) -> bool:
        clean_new = new_name.replace("\r", " ").replace("\n", " ").strip()
        if not old_name or not clean_new or old_name == clean_new or clean_new == UNCATEGORIZED:
            return False
        if old_name not in self._folder_meta:
            return False
        was_archived = self._folder_meta.pop(old_name)
        self._folder_meta[clean_new] = self._folder_meta.get(clean_new, was_archived)
        self._save_folders()
        for note in self.notes.values():
            if note.folder == old_name:
                note.folder = clean_new
                self.save_note(note, touch_updated=False)
        return True

    def toggle_archive_folder(self, name: str) -> bool | None:
        if name not in self._folder_meta:
            return None
        new_state = not self._folder_meta[name]
        self._folder_meta[name] = new_state
        self._save_folders()
        return new_state

    def delete_folder(self, name: str) -> int:
        """Delete folder entry and move its notes safely to uncategorized (never deletes notes)."""
        if name not in self._folder_meta:
            return 0
        self._folder_meta.pop(name, None)
        self._save_folders()
        moved = 0
        for note in self.notes.values():
            if note.folder == name:
                note.folder = ""
                self.save_note(note, touch_updated=False)
                moved += 1
        return moved

    # --- Querying & Sorting ---

    def query_notes(
        self,
        view: str = "all",
        folder_filter: str = "",
        search: str = "",
    ) -> list[Note]:
        """Return filtered and sorted notes for the requested view."""
        tokens = [tok.lower() for tok in search.strip().split() if tok]
        result: list[Note] = []

        for note in self.notes.values():
            if view == "trash":
                if not note.is_deleted:
                    continue
            elif view == "archived":
                if note.is_deleted or not self.is_note_effectively_archived(note):
                    continue
            elif view == "folder":
                if note.is_deleted:
                    continue
                if folder_filter == UNCATEGORIZED:
                    if note.folder or note.archived:
                        continue
                elif folder_filter:
                    if note.folder != folder_filter:
                        continue
                else:
                    if self.is_note_effectively_archived(note):
                        continue
            else:  # "all"
                if note.is_deleted:
                    continue
                # When searching in "all", include archived notes too so nothing gets lost
                if not tokens and self.is_note_effectively_archived(note):
                    continue

            if tokens:
                haystack = f"{note.title}\n{note.folder}\n{note.body}".lower()
                if not all(tok in haystack for tok in tokens):
                    continue
            result.append(note)

        if view == "trash":
            result.sort(key=lambda n: parse_iso(n.deleted_at), reverse=True)
        elif view == "archived":
            result.sort(key=lambda n: parse_iso(n.updated_at), reverse=True)
        else:
            result.sort(
                key=lambda n: (
                    1 if n.pinned else 0,
                    parse_iso(n.updated_at).timestamp(),
                ),
                reverse=True,
            )
        return result

    def is_git_repo(self) -> bool:
        """Fast check whether notes_dir is tracked by Git."""
        cur = self.notes_dir.resolve()
        for candidate in (cur, *cur.parents):
            if (candidate / ".git").exists():
                return True
        return False


def git_sync(notes_dir: Path, timeout: float = 10.0) -> tuple[bool, str]:
    """Commit local note changes and pull/push if `notes_dir` is a Git repository."""
    def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(notes_dir), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    try:
        probe = _run(["rev-parse", "--is-inside-work-tree"])
    except FileNotFoundError:
        return False, "未找到 git 命令，无法执行同步"
    except subprocess.TimeoutExpired:
        return False, "Git 检查超时"

    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return False, f"未启用 Git 同步（可在 {notes_dir} 执行 git init 并绑定远程仓库实现多机同步）"

    try:
        status = _run(["status", "--porcelain"])
        committed = False
        if status.returncode == 0 and status.stdout.strip():
            add = _run(["add", "-A"])
            if add.returncode != 0:
                return False, f"git add 失败: {add.stderr.strip() or 'unknown'}"
            commit = _run(["commit", "-m", f"herdr-notes sync ({now_iso()})"])
            if commit.returncode != 0 and "nothing to commit" not in (commit.stdout + commit.stderr):
                return False, f"git commit 失败: {commit.stderr.strip() or commit.stdout.strip()}"
            committed = True

        upstream = _run(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"])
        if upstream.returncode != 0:
            if committed:
                return True, "✓ 已本地提交（尚未配置远程分支 upstream，跳过 push）"
            return True, "✓ 本地已是最新（未配置远程分支 upstream）"

        pull = _run(["pull", "--rebase", "--autostash"])
        if pull.returncode != 0:
            return False, f"git pull --rebase 失败: {pull.stderr.strip() or pull.stdout.strip()}"

        push = _run(["push"])
        if push.returncode != 0:
            return False, f"git push 失败: {push.stderr.strip() or push.stdout.strip()}"

        return True, "✓ Git 同步完成（已拉取并推送）" if committed else "✓ Git 已同步至最新"
    except subprocess.TimeoutExpired:
        return False, "Git 同步超时（请检查网络或 SSH 认证）"
    except OSError as exc:
        return False, f"Git 同步异常: {exc}"
