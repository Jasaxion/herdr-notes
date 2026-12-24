"""Tests for Markdown + frontmatter persistence, folder organization, todos, code blocks, and Git sync."""

from pathlib import Path
import subprocess
import tempfile
import unittest

from herdr_notes.store import (
    UNCATEGORIZED,
    NoteStore,
    extract_code_blocks,
    git_sync,
    resolve_notes_dir,
    todo_stats,
    toggle_todo_line,
)


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_first_run_seed_only_once(self) -> None:
        store = NoteStore(self.root / "notes", seed_if_empty=True)
        self.assertEqual(len(store.notes), 1)
        only = next(iter(store.notes.values()))
        self.assertEqual(only.folder, "入门")
        self.assertTrue(only.pinned)

        # Deleting seeded note must NOT re-seed on next load
        store.hard_delete(only.id)
        store2 = NoteStore(self.root / "notes", seed_if_empty=True)
        self.assertEqual(len(store2.notes), 0)

    def test_frontmatter_roundtrip_and_plain_md_import(self) -> None:
        notes_dir = self.root / "notes"
        store = NoteStore(notes_dir, seed_if_empty=False)
        n = store.create_note(
            body="# Agent Prompt\n\n请检查边界条件\n- [ ] 测试 A\n- [x] 测试 B\n",
            folder="Prompts",
            pinned=True,
        )
        self.assertEqual(n.title, "Agent Prompt")
        self.assertEqual(n.snippet, "请检查边界条件")
        self.assertEqual(n.todo_progress, (1, 2))

        # External plain markdown file dropped in by user or agent
        plain = notes_dir / "external-agent-note.md"
        plain.write_text("外部写入的备忘\n第二行预览\n", encoding="utf-8")

        reloaded = NoteStore(notes_dir, seed_if_empty=False)
        self.assertIn(n.id, reloaded.notes)
        self.assertEqual(reloaded.notes[n.id].folder, "Prompts")
        self.assertTrue(reloaded.notes[n.id].pinned)
        self.assertIn("external-agent-note", reloaded.notes)
        self.assertEqual(reloaded.notes["external-agent-note"].title, "外部写入的备忘")

    def test_folder_lifecycle_never_deletes_notes(self) -> None:
        store = NoteStore(self.root / "notes", seed_if_empty=False)
        store.create_folder("项目A")
        n1 = store.create_note(body="# 任务1", folder="项目A")
        n2 = store.create_note(body="# 任务2", folder="")

        self.assertEqual(len(store.query_notes(view="folder", folder_filter="项目A")), 1)
        self.assertEqual(len(store.query_notes(view="folder", folder_filter=UNCATEGORIZED)), 1)

        # Rename folder updates notes
        self.assertTrue(store.rename_folder("项目A", "项目A-新"))
        self.assertEqual(store.get(n1.id).folder, "项目A-新")

        # Archive folder moves notes out of active view into archived view
        self.assertTrue(store.toggle_archive_folder("项目A-新"))
        self.assertEqual([x.id for x in store.query_notes(view="all")], [n2.id])
        self.assertEqual([x.id for x in store.query_notes(view="archived")], [n1.id])
        # Searching in "all" still discovers archived notes
        self.assertEqual([x.id for x in store.query_notes(view="all", search="任务1")], [n1.id])

        # Delete folder moves notes back to uncategorized without deleting them
        moved = store.delete_folder("项目A-新")
        self.assertEqual(moved, 1)
        self.assertEqual(store.get(n1.id).folder, "")
        self.assertEqual(store.active_count(), 2)

    def test_pin_archive_trash_restore_and_empty_trash(self) -> None:
        store = NoteStore(self.root / "notes", seed_if_empty=False)
        n1 = store.create_note(body="旧笔记")
        n2 = store.create_note(body="新笔记")
        store.toggle_pin(n1.id)
        ordered = store.query_notes(view="all")
        self.assertEqual(ordered[0].id, n1.id)

        store.soft_delete(n1.id)
        self.assertEqual(store.trash_count(), 1)
        self.assertEqual([n.id for n in store.query_notes(view="all")], [n2.id])

        store.restore(n1.id)
        self.assertEqual(store.trash_count(), 0)
        self.assertEqual(store.active_count(), 2)

        store.soft_delete(n2.id)
        self.assertEqual(store.empty_trash(), 1)
        self.assertIsNone(store.get(n2.id))

    def test_todo_toggle_and_code_block_extraction(self) -> None:
        body = (
            "# Demo\n"
            "- [ ] 第一项\n"
            "- [x] 第二项\n"
            "```bash\n"
            "git status\n"
            "git diff\n"
            "```\n"
            "```python\n"
            "print('hi')\n"
            "```\n"
        )
        self.assertEqual(todo_stats(body), (1, 2))
        toggled, changed = toggle_todo_line(body, 1)
        self.assertTrue(changed)
        self.assertEqual(todo_stats(toggled), (2, 2))
        _, unchanged = toggle_todo_line(body, 0)
        self.assertFalse(unchanged)

        blocks = extract_code_blocks(body)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0].lang, "bash")
        self.assertEqual(blocks[0].content, "git status\ngit diff")
        self.assertEqual(blocks[1].lang, "python")
        self.assertEqual(blocks[1].content, "print('hi')")

    def test_resolve_notes_dir_priority(self) -> None:
        cfg_dir = self.root / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "config.json").write_text('{"notes_dir": "/tmp/custom-notes"}', encoding="utf-8")
        self.assertEqual(
            resolve_notes_dir({"HERDR_PLUGIN_CONFIG_DIR": str(cfg_dir)}),
            Path("/tmp/custom-notes"),
        )
        self.assertEqual(
            resolve_notes_dir({"HERDR_NOTES_DIR": "/tmp/env-notes", "HERDR_PLUGIN_CONFIG_DIR": str(cfg_dir)}),
            Path("/tmp/env-notes"),
        )

    def test_git_sync_non_repo_and_local_repo(self) -> None:
        non_repo = self.root / "plain"
        non_repo.mkdir()
        ok, msg = git_sync(non_repo)
        self.assertFalse(ok)
        self.assertIn("git init", msg)

        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
        (repo / "a.md").write_text("hello\n", encoding="utf-8")
        ok2, msg2 = git_sync(repo)
        self.assertTrue(ok2, msg2)
        self.assertIn("本地提交", msg2)


if __name__ == "__main__":
    unittest.main()
