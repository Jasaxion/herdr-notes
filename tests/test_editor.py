"""Tests for multiline UTF-8/CJK TextEditor, smart lists, Undo/Redo, and Bracketed Paste."""

import unittest

from herdr_notes.editor import TextEditor


class EditorTests(unittest.TestCase):
    def test_cjk_insert_backspace_and_word_kill(self) -> None:
        ed = TextEditor("")
        for ch in "你好 world 测试":
            ed.insert_char(ch)
        self.assertEqual(ed.text, "你好 world 测试")
        ed.delete_word_back()
        self.assertEqual(ed.text, "你好 world ")
        ed.delete_word_back()
        self.assertEqual(ed.text, "你好 ")
        ed.backspace()
        ed.backspace()
        self.assertEqual(ed.text, "你")

    def test_smart_todo_and_list_continuation(self) -> None:
        ed = TextEditor("- [ ] 任务一")
        ed.newline_smart()
        self.assertEqual(ed.text, "- [ ] 任务一\n- [ ] ")
        # Pressing Enter on empty todo item cleanly exits the list
        ed.newline_smart()
        self.assertEqual(ed.text, "- [ ] 任务一\n")

        ed2 = TextEditor("1. 第一步")
        ed2.newline_smart()
        self.assertEqual(ed2.text, "1. 第一步\n2. ")
        ed2.newline_smart()
        self.assertEqual(ed2.text, "1. 第一步\n")

    def test_bracketed_paste_is_atomic_and_preserves_indentation(self) -> None:
        ed = TextEditor("- [ ] 头部\n")
        pasted = "  line1\r\n  - [ ] line2\r\n    中文缩进"
        ed.insert_paste(pasted)
        self.assertEqual(ed.text, "- [ ] 头部\n  line1\n  - [ ] line2\n    中文缩进")
        # Single Undo reverts the whole paste atomically
        self.assertTrue(ed.undo())
        self.assertEqual(ed.text, "- [ ] 头部\n")
        self.assertTrue(ed.redo())
        self.assertEqual(ed.text, "- [ ] 头部\n  line1\n  - [ ] line2\n    中文缩进")

    def test_indent_unindent_and_line_kills(self) -> None:
        ed = TextEditor("hello\nworld")
        ed.move_doc_start()
        ed.indent()
        self.assertEqual(ed.text, "  hello\nworld")
        ed.unindent()
        self.assertEqual(ed.text, "hello\nworld")
        ed.move_line_end()
        ed.kill_to_line_start()
        self.assertEqual(ed.text, "\nworld")
        ed.kill_to_line_end()
        self.assertEqual(ed.text, "world")

    def test_visual_soft_wrap_up_down_movement(self) -> None:
        ed = TextEditor("1234567890")
        ed.cursor = 2  # row 0, col 2 when wrap_width=5
        ed.move_down(wrap_width=5)
        self.assertEqual(ed.cursor, 7)  # row 1, col 2
        ed.move_up(wrap_width=5)
        self.assertEqual(ed.cursor, 2)

    def test_character_selection_replace_delete_and_undo(self) -> None:
        ed = TextEditor("你好 world 测试")
        ed.cursor = 3  # at 'w'
        for _ in range(5):
            ed.move_right(extend=True)
        self.assertTrue(ed.has_selection())
        self.assertEqual(ed.selected_text(), "world")

        # Typing replaces selection atomically with 1-step undo
        ed.insert_char("X")
        self.assertEqual(ed.text, "你好 X 测试")
        self.assertFalse(ed.has_selection())
        self.assertTrue(ed.undo())
        self.assertEqual(ed.text, "你好 world 测试")

        # Mark + delete_selection removes range and undo restores it
        ed.cursor = 0
        self.assertTrue(ed.toggle_mark())
        ed.move_right(extend=True)
        ed.move_right(extend=True)
        self.assertEqual(ed.selected_text(), "你好")
        ed.backspace()
        self.assertEqual(ed.text, " world 测试")
        self.assertTrue(ed.undo())
        self.assertEqual(ed.text, "你好 world 测试")


if __name__ == "__main__":
    unittest.main()
