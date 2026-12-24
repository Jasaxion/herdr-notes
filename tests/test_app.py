"""Headless TUI workflow tests and real PTY subprocess E2E smoke test."""

import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import struct
import subprocess
import tempfile
import termios
import time
import unittest

from herdr_notes.app import KeyEvent, MouseEvent, NotesApp, PasteEvent
from herdr_notes.herdr_bridge import CommandResult, PluginContext
from herdr_notes.store import NoteStore
from herdr_notes.term import InputParser, external_editor_label, resolve_external_editor

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")


def _strip_ansi(lines: list[str]) -> list[str]:
    return [_ANSI_RE.sub("", ln) for ln in lines]


class AppWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.notes_dir = Path(self._tmp.name) / "notes"
        self.store = NoteStore(self.notes_dir, seed_if_empty=False)
        self.emitted_osc: list[bytes] = []
        self.herdr_calls: list[list[str]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _mock_runner(self, args: list[str]) -> CommandResult:
        self.herdr_calls.append(args)
        if args[1:3] == ["agent", "get"]:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "result": {
                            "agent": {
                                "agent": "claude",
                                "agent_status": "idle",
                                "pane_id": "w1:p1",
                            }
                        }
                    }
                ),
                "",
            )
        return CommandResult(0, "{}", "")

    def _make_app(self) -> NotesApp:
        return NotesApp(
            store=self.store,
            context=PluginContext(target_pane_id="w1:p1", target_agent="claude"),
            tty_emit=lambda b: (self.emitted_osc.append(b) or True),
            herdr_runner=self._mock_runner,
        )

    def test_new_note_blank_discard_vs_edit_autosave_and_esc_hierarchy(self) -> None:
        app = self._make_app()
        app.render(104, 30)

        # Press n -> creates ephemeral blank note -> Esc discards it cleanly without quitting
        app.handle_event(KeyEvent("char", "n"))
        self.assertEqual(app.mode, "edit")
        app.handle_event(KeyEvent("esc"))
        self.assertEqual(app.mode, "browse")
        self.assertFalse(app.quit)
        self.assertEqual(len(self.store.notes), 0)

        # Create real note with Chinese + Paste -> Esc returns to Browse & saves
        app.handle_event(KeyEvent("char", "n"))
        for ch in "# 每日待办":
            app.handle_event(KeyEvent("char", ch))
        app.handle_event(KeyEvent("enter"))
        app.handle_event(PasteEvent("- [ ] 写单测\n- [ ] 发版"))
        frame_edit = app.render(104, 30)
        self.assertTrue(frame_edit.cursor_visible)

        app.handle_event(KeyEvent("esc"))
        self.assertEqual(app.mode, "browse")
        self.assertFalse(app.quit)
        self.assertEqual(len(self.store.notes), 1)
        note = app.current_note()
        self.assertIsNotNone(note)
        self.assertEqual(note.title, "每日待办")
        self.assertEqual(note.todo_progress, (0, 2))

        # Esc in Browse quits cleanly
        app.handle_event(KeyEvent("esc"))
        self.assertTrue(app.quit)

    def test_todo_toggle_folder_organization_and_code_block_picker(self) -> None:
        self.store.create_note(
            body=(
                "# 调试 Prompt\n"
                "- [ ] 检查日志\n"
                "```bash\n"
                "ls -la\n"
                "```\n"
                "```sql\n"
                "SELECT 1;\n"
                "```\n"
            )
        )
        app = self._make_app()
        app.render(104, 30)

        # Press x from list -> focuses right preview at first todo -> Space toggles it!
        app.handle_event(KeyEvent("char", "x"))
        self.assertEqual(app.browse_focus, "right")
        app.handle_event(KeyEvent("char", " "))
        self.assertEqual(app.current_note().todo_progress, (1, 1))

        # Move to newly created folder via modal m -> + -> type name -> Enter
        app.handle_event(KeyEvent("char", "h"))
        app.handle_event(KeyEvent("char", "m"))
        self.assertEqual(app.modal.kind, "folder_move")
        app.handle_event(KeyEvent("char", "+"))
        for ch in "提示词":
            app.handle_event(KeyEvent("char", ch))
        app.handle_event(KeyEvent("enter"))
        self.assertEqual(app.current_note().folder, "提示词")

        # Code block picker (2 blocks) -> press '2' copies second block via OSC 52
        app.handle_event(KeyEvent("char", "c"))
        self.assertEqual(app.modal.kind, "code_picker")
        app.handle_event(KeyEvent("char", "2"))
        self.assertEqual(app.modal.kind, "none")
        self.assertTrue(any(b"\x1b]52;c;" in seq for seq in self.emitted_osc))

        # Paste to Agent ('p') sends bracketed paste and closes popup
        app.handle_event(KeyEvent("char", "p"))
        self.assertTrue(app.quit)
        self.assertTrue(any(call[1:3] == ["pane", "send-text"] for call in self.herdr_calls))

    def test_narrow_layout_and_mouse_todo_click(self) -> None:
        self.store.create_note(body="# 窄屏测试\n- [ ] 点击我\n")
        app = self._make_app()
        # Narrow layout shows list first
        f1 = _strip_ansi(app.render(56, 20).lines)
        self.assertTrue(any("窄屏测试" in ln for ln in f1))

        # Enter opens right detail full-width on narrow screen
        app.handle_event(KeyEvent("enter"))
        self.assertEqual(app.browse_focus, "right")
        f2 = _strip_ansi(app.render(56, 20).lines)
        todo_row = next(i for i, ln in enumerate(f2) if "点击我" in ln)

        # Clean tap (press + release) on the todo line toggles checkbox immediately!
        app.handle_event(MouseEvent(button=0, col=4, row=todo_row, pressed=True))
        app.handle_event(MouseEvent(button=0, col=4, row=todo_row, pressed=False))
        self.assertEqual(app.current_note().todo_progress, (1, 1))

    def test_narrow_mobile_touch_layout_40x18(self) -> None:
        self.store.create_note(body="# 手机端测试\n- [ ] 点选返回按钮\n")
        app = self._make_app()
        # Narrow List screen at 40x18 shows all compact tabs + close chip [关]
        list_lines = _strip_ansi(app.render(40, 18).lines)
        self.assertIn("1:全(1)", list_lines[0])
        self.assertIn("2:类", list_lines[0])
        self.assertIn("3:档", list_lines[0])
        self.assertIn("4:删", list_lines[0])
        self.assertIn("[关]", list_lines[0])

        # Tap note row (row 2) -> opens Detail screen
        app.handle_event(MouseEvent(button=0, col=5, row=2, pressed=True))
        app.handle_event(MouseEvent(button=0, col=5, row=2, pressed=False))
        self.assertEqual(app.browse_focus, "right")

        detail_lines = _strip_ansi(app.render(40, 18).lines)
        self.assertIn("[< 列表]", detail_lines[0])
        self.assertIn("[关]", detail_lines[0])
        self.assertIn("e Helix", detail_lines[-1])

        # Tap [< 列表] at row 0, col 2 -> returns cleanly to List screen
        app.handle_event(MouseEvent(button=0, col=2, row=0, pressed=True))
        app.handle_event(MouseEvent(button=0, col=2, row=0, pressed=False))
        self.assertEqual(app.browse_focus, "left")

        # Tap [关] at top-right -> quits cleanly
        app.render(40, 18)
        app.handle_event(MouseEvent(button=0, col=38, row=0, pressed=True))
        app.handle_event(MouseEvent(button=0, col=38, row=0, pressed=False))
        self.assertTrue(app.quit)

    def test_touch_drag_scroll_and_swipe_gestures(self) -> None:
        long_body = "# 长文手势\n- [ ] 不应误触的待办\n" + "\n".join(f"第 {i} 行内容" for i in range(1, 25))
        self.store.create_note(body=long_body)
        app = self._make_app()
        app.render(42, 16)

        # Swipe Left on narrow List opens Detail view
        app.handle_event(MouseEvent(button=0, col=30, row=6, pressed=True))
        app.handle_event(MouseEvent(button=32, col=20, row=6, pressed=True))
        app.handle_event(MouseEvent(button=0, col=12, row=6, pressed=False))
        self.assertEqual(app.browse_focus, "right")

        detail_lines = _strip_ansi(app.render(42, 16).lines)
        todo_row = next(i for i, ln in enumerate(detail_lines) if "不应误触" in ln)

        # Vertical drag starting ON the todo row scrolls content DOWN without toggling the todo!
        app.handle_event(MouseEvent(button=0, col=6, row=todo_row, pressed=True))
        app.handle_event(MouseEvent(button=32, col=6, row=todo_row - 3, pressed=True))
        app.handle_event(MouseEvent(button=0, col=6, row=todo_row - 3, pressed=False))
        self.assertEqual(app.current_note().todo_progress, (0, 1))
        self.assertGreater(app.preview_cursor_row, 0)

        # Swipe Right on narrow Detail returns cleanly to List view
        app.handle_event(MouseEvent(button=0, col=5, row=8, pressed=True))
        app.handle_event(MouseEvent(button=32, col=18, row=8, pressed=True))
        app.handle_event(MouseEvent(button=0, col=24, row=8, pressed=False))
        self.assertEqual(app.browse_focus, "left")

    def test_editor_resolution_and_helix_label(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bin_dir = Path(td) / "bin"
            cfg_dir = Path(td) / "cfg"
            bin_dir.mkdir()
            cfg_dir.mkdir()
            for name in ("hx", "vim"):
                exe = bin_dir / name
                exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                exe.chmod(0o755)

            base_env = {"PATH": str(bin_dir), "HERDR_PLUGIN_CONFIG_DIR": str(cfg_dir)}
            # Fallback prefers hx over vim when both exist
            self.assertEqual(resolve_external_editor(base_env), [str(bin_dir / "hx")])
            self.assertEqual(external_editor_label(base_env), "Helix")

            # config.json overrides fallback and VISUAL/EDITOR
            (cfg_dir / "config.json").write_text('{"editor": "vim"}', encoding="utf-8")
            env_with_editor = {**base_env, "EDITOR": "hx"}
            self.assertEqual(resolve_external_editor(env_with_editor), [str(bin_dir / "vim")])
            self.assertEqual(external_editor_label(env_with_editor), "Vim")

            # HERDR_NOTES_EDITOR overrides config.json
            env_override = {**env_with_editor, "HERDR_NOTES_EDITOR": "hx --health"}
            self.assertEqual(resolve_external_editor(env_override), [str(bin_dir / "hx"), "--health"])
            self.assertEqual(external_editor_label(env_override), "Helix")

    def test_browse_visual_line_and_paragraph_selection_paste_and_delete_undo(self) -> None:
        body = (
            "# 标题\n"
            "\n"
            "第一段第一行\n"
            "第一段第二行\n"
            "\n"
            "第二段保留\n"
        )
        self.store.create_note(body=body)
        app = self._make_app()
        app.render(104, 30)

        # Move into preview row 2 ("第一段第一行") and press v twice -> expands to full paragraph!
        app.handle_event(KeyEvent("char", "l"))
        app.handle_event(KeyEvent("char", "j"))
        app.handle_event(KeyEvent("char", "j"))
        app.handle_event(KeyEvent("char", "v"))
        app.handle_event(KeyEvent("char", "v"))
        self.assertEqual(app._visual_selected_text(), "第一段第一行\n第一段第二行")

        # Delete selected paragraph -> verify deleted + undo restores it!
        app.handle_event(KeyEvent("char", "d"))
        self.assertNotIn("第一段第一行", app.current_note().body)
        self.assertIn("第二段保留", app.current_note().body)
        app.handle_event(KeyEvent("char", "u"))
        self.assertIn("第一段第一行", app.current_note().body)

        # Select paragraph again and paste ONLY the selected paragraph into Agent ('p')
        app.render(104, 30)
        app.handle_event(KeyEvent("char", "v"))
        app.handle_event(KeyEvent("char", "v"))
        app.handle_event(KeyEvent("char", "p"))
        self.assertTrue(app.quit)
        send_calls = [c for c in self.herdr_calls if c[1:3] == ["pane", "send-text"]]
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(send_calls[0][4], "\x1b[200~第一段第一行\n第一段第二行\x1b[201~")

    def test_edit_mouse_drag_select_cjk_alignment_copy_delete_and_footer_paste(self) -> None:
        self.store.create_note(body="前缀 中文提示词 后缀\n第二行内容")
        app = self._make_app()
        app.render(100, 26)
        app.handle_event(KeyEvent("char", "i"))
        app.render(100, 26)

        ex, ey, _ew, _eh = app._edit_viewport_rect
        # Drag across "中文提示词" (columns 5..15 in "前缀 中文提示词 后缀": "前缀 "=5 cols, "中文提示词"=10 cols)
        app.handle_event(MouseEvent(button=0, col=ex + 5, row=ey, pressed=True))
        app.handle_event(MouseEvent(button=32, col=ex + 15, row=ey, pressed=True))
        app.handle_event(MouseEvent(button=0, col=ex + 15, row=ey, pressed=False))
        self.assertEqual(app.editor.selected_text(), "中文提示词")

        # Render frame with selection highlight and verify strict CJK alignment (every line == 100 cols)
        from herdr_notes.width import string_width

        frame = app.render(100, 26)
        stripped = _strip_ansi(frame.lines)
        self.assertEqual(string_width(stripped[ey]), 100)
        self.assertIn("Ctrl+P 填入", stripped[-1])

        # Ctrl+C copies selection WITHOUT leaving Edit mode!
        app.handle_event(KeyEvent("ctrl+c"))
        self.assertEqual(app.mode, "edit")
        self.assertTrue(any(b"\x1b]52;c;" in seq for seq in self.emitted_osc))

        # Clicking footer "Ctrl+P 填入" chip preserves selection and pastes ONLY "中文提示词" to Agent!
        paste_col = stripped[-1].index("Ctrl+P")
        app.handle_event(MouseEvent(button=0, col=paste_col + 1, row=25, pressed=True))
        app.handle_event(MouseEvent(button=0, col=paste_col + 1, row=25, pressed=False))
        self.assertTrue(app.quit)
        send_calls = [c for c in self.herdr_calls if c[1:3] == ["pane", "send-text"]]
        self.assertEqual(send_calls[-1][4], "\x1b[200~中文提示词\x1b[201~")

    def test_csi_u_super_shortcuts_and_key_release_ignore(self) -> None:
        parser = InputParser()
        # Cmd+C, Cmd+C with shifted+press, Cmd+C release (ignored), Cmd+A, Cmd+Shift+Z, modifyOtherKeys Cmd+C
        parser.feed(b"\x1b[99;9u\x1b[99:67;9:1u\x1b[99;9:3u\x1b[97;9u\x1b[122;10u\x1b[27;9;99~")
        evs = parser.drain()
        self.assertEqual(
            evs,
            [
                KeyEvent("super+c"),
                KeyEvent("super+c"),
                KeyEvent("super+a"),
                KeyEvent("super+shift+z"),
                KeyEvent("super+c"),
            ],
        )

    def test_edit_auto_copy_on_mouse_select_and_cmd_c(self) -> None:
        from herdr_notes.herdr_bridge import osc52_sequence

        self.store.create_note(body="hello 世界 test")
        app = self._make_app()
        app.render(90, 22)
        app.handle_event(KeyEvent("char", "i"))
        app.render(90, 22)

        ex, ey, _ew, _eh = app._edit_viewport_rect
        # Drag across "世界" (cols 6..10 after "hello ") and release WITHOUT pressing any key
        app.handle_event(MouseEvent(button=0, col=ex + 6, row=ey, pressed=True))
        app.handle_event(MouseEvent(button=32, col=ex + 10, row=ey, pressed=True))
        app.handle_event(MouseEvent(button=0, col=ex + 10, row=ey, pressed=False))
        self.assertEqual(app.editor.selected_text(), "世界")
        # OSC 52 was ALREADY emitted on mouse release (for macOS terminals that swallow Cmd+C!)
        self.assertIn(osc52_sequence("世界"), self.emitted_osc)

        # Explicit Cmd+C (super+c) also copies selection without leaving Edit mode
        self.emitted_osc.clear()
        app.handle_event(KeyEvent("super+c"))
        self.assertEqual(app.mode, "edit")
        self.assertIn(osc52_sequence("世界"), self.emitted_osc)

        # Cmd+A (super+a) selects all and emits OSC 52
        self.emitted_osc.clear()
        app.handle_event(KeyEvent("super+a"))
        self.assertEqual(app.editor.selected_text(), "hello 世界 test")
        self.assertIn(osc52_sequence("hello 世界 test"), self.emitted_osc)

    def test_input_parser_utf8_mouse_and_paste(self) -> None:
        parser = InputParser()
        parser.feed(b"\x1b[200~\xe4\xbd\xa0\xe5\xa5\xbd\nworld\x1b[201~\x1b[<0;5;3M\x1b[A\x1b")
        evs = parser.drain()
        self.assertEqual(evs[0], PasteEvent("你好\nworld"))
        self.assertEqual(evs[1], MouseEvent(button=0, col=4, row=2, pressed=True))
        self.assertEqual(evs[2], KeyEvent("up"))
        self.assertEqual(evs[3], KeyEvent("esc"))


class PtyEndToEndTests(unittest.TestCase):
    def test_real_pty_launch_cjk_copy_and_pollhup_clean_exit(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        launch_sh = repo_root / "bin" / "launch.sh"
        with tempfile.TemporaryDirectory() as td:
            notes_dir = Path(td) / "notes"
            master_fd, slave_fd = pty.openpty()
            # Set realistic popup terminal size: 30 rows x 100 cols
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
            env = dict(os.environ)
            env["HERDR_NOTES_DIR"] = str(notes_dir)
            env["HERDR_PLUGIN_ROOT"] = str(repo_root)
            env.pop("HERDR_NOTES_MODE", None)

            proc = subprocess.Popen(
                ["bash", str(launch_sh), "ui"],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=env,
                close_fds=True,
            )
            os.close(slave_fd)

            def _drain(duration: float = 0.4) -> bytes:
                out = bytearray()
                deadline = time.monotonic() + duration
                while time.monotonic() < deadline:
                    r, _, _ = select.select([master_fd], [], [], 0.05)
                    if r:
                        try:
                            chunk = os.read(master_fd, 8192)
                            if not chunk:
                                break
                            out.extend(chunk)
                        except OSError:
                            break
                return bytes(out)

            try:
                boot = _drain(0.8)
                self.assertIn(b"Herdr Notes", boot)
                self.assertIn(b"\x1b[?1049h", boot)

                # Press 'n', type Chinese via UTF-8, Esc to save, 'y' to copy (emits OSC 52)
                os.write(master_fd, "n# PTY中文测试\r- [ ] 自动保存验证".encode("utf-8"))
                _drain(0.3)
                os.write(master_fd, b"\x1b")
                _drain(0.25)
                os.write(master_fd, b"y")
                copy_out = _drain(0.3)
                self.assertIn(b"\x1b]52;c;", copy_out)

                # Close master PTY fd abruptly to simulate Herdr popup hangup -> must exit cleanly (not spin)
                os.close(master_fd)
                master_fd = -1
                rc = proc.wait(timeout=4.0)
                self.assertEqual(rc, 0)

                # Verify note was persisted on disk!
                saved_files = list(notes_dir.glob("*.md"))
                self.assertTrue(any("PTY中文测试" in f.read_text(encoding="utf-8") for f in saved_files))
            finally:
                if master_fd >= 0:
                    os.close(master_fd)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
