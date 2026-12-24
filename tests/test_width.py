"""Tests for CJK display width, strict column fitting, and soft-wrap cursor mapping."""

import unittest

from herdr_notes.width import (
    char_width,
    fit_width,
    string_width,
    truncate_to_width,
    wrap_lines_with_cursor,
)


class WidthTests(unittest.TestCase):
    def test_cjk_and_ascii_widths(self) -> None:
        self.assertEqual(char_width("a"), 1)
        self.assertEqual(char_width("中"), 2)
        self.assertEqual(char_width("，"), 2)
        self.assertEqual(char_width("\x07"), 0)
        self.assertEqual(string_width("你好ab"), 6)

    def test_fit_width_strict_column_alignment_with_cjk(self) -> None:
        for target in (4, 5, 6, 7, 10, 15):
            for sample in ("你好世界测试", "abc中文def", "短", "", "a\tb\nc"):
                fitted = fit_width(sample, target)
                self.assertEqual(
                    string_width(fitted),
                    target,
                    f"fit_width({sample!r}, {target}) produced {fitted!r} width {string_width(fitted)}",
                )

    def test_truncate_adds_ellipsis_without_overflow(self) -> None:
        out = truncate_to_width("这是一个很长的中文标题", 7)
        self.assertTrue(out.endswith("…"))
        self.assertLessEqual(string_width(out), 7)

    def test_soft_wrap_wide_char_boundary_and_cursor_mapping(self) -> None:
        # "abcd" (4 cols) + "中" (2 cols) at max_width=5 must wrap "中" to row 1
        lay = wrap_lines_with_cursor("abcd中x", max_width=5, cursor_idx=4)
        self.assertEqual([r.text for r in lay.rows], ["abcd", "中x"])
        self.assertEqual((lay.cursor_row, lay.cursor_col), (1, 0))

        # Cursor after "中" -> index 5 -> row 1, col 2
        lay2 = wrap_lines_with_cursor("abcd中x", max_width=5, cursor_idx=5)
        self.assertEqual((lay2.cursor_row, lay2.cursor_col), (1, 2))

        # Reverse mapping from visual (row=1, col=2) -> index 5
        self.assertEqual(lay2.cursor_index_at(1, 2), 5)
        self.assertEqual(lay2.cursor_index_at(0, 3), 3)

    def test_empty_and_trailing_newline(self) -> None:
        lay_empty = wrap_lines_with_cursor("", max_width=10, cursor_idx=0)
        self.assertEqual(len(lay_empty.rows), 1)
        self.assertEqual((lay_empty.cursor_row, lay_empty.cursor_col), (0, 0))

        lay_nl = wrap_lines_with_cursor("第一行\n", max_width=10, cursor_idx=4)
        self.assertEqual(len(lay_nl.rows), 2)
        self.assertEqual((lay_nl.cursor_row, lay_nl.cursor_col), (1, 0))


if __name__ == "__main__":
    unittest.main()
