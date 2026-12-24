"""East-Asian CJK display width, strict column fitting, and soft-wrap layout."""

from __future__ import annotations

from dataclasses import dataclass
import unicodedata

TAB_WIDTH = 4


def char_width(ch: str, tab_width: int = TAB_WIDTH) -> int:
    """Return terminal display column width for a single Unicode codepoint."""
    if not ch:
        return 0
    if ch == "\t":
        return tab_width
    code = ord(ch)
    if code < 32 or (0x7F <= code < 0xA0):
        return 0
    if unicodedata.combining(ch):
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def sanitize_line(text: str, tab_width: int = TAB_WIDTH) -> str:
    """Strip non-printable control chars (except newlines) and expand tabs."""
    out: list[str] = []
    for ch in text:
        if ch == "\t":
            out.append(" " * tab_width)
        elif ch == "\n":
            out.append("\n")
        else:
            code = ord(ch)
            if code < 32 or (0x7F <= code < 0xA0):
                continue
            out.append(ch)
    return "".join(out)


def string_width(text: str, tab_width: int = TAB_WIDTH) -> int:
    """Return total terminal display column width of a single-line string."""
    total = 0
    for ch in text:
        total += char_width(ch, tab_width=tab_width)
    return total


def truncate_to_width(text: str, max_width: int, ellipsis: str = "…", tab_width: int = TAB_WIDTH) -> str:
    """Truncate text so its display width is <= max_width, appending ellipsis when cut."""
    if max_width <= 0:
        return ""
    clean = sanitize_line(text.replace("\r", " ").replace("\n", " "), tab_width=tab_width)
    total = string_width(clean, tab_width=tab_width)
    if total <= max_width:
        return clean

    ell_w = string_width(ellipsis, tab_width=tab_width) if ellipsis else 0
    if ell_w >= max_width:
        # Fallback if width is tiny (e.g. 1 col)
        out: list[str] = []
        used = 0
        for ch in clean:
            cw = char_width(ch, tab_width=tab_width)
            if used + cw > max_width:
                break
            out.append(ch)
            used += cw
        return "".join(out)

    limit = max_width - ell_w
    out = []
    used = 0
    for ch in clean:
        cw = char_width(ch, tab_width=tab_width)
        if used + cw > limit:
            break
        out.append(ch)
        used += cw
    return "".join(out) + ellipsis


def fit_width(
    text: str,
    width: int,
    align: str = "left",
    ellipsis: str = "…",
    tab_width: int = TAB_WIDTH,
) -> str:
    """Truncate and pad text so its visible display width is strictly equal to `width`."""
    if width <= 0:
        return ""
    clipped = truncate_to_width(text, width, ellipsis=ellipsis, tab_width=tab_width)
    w = string_width(clipped, tab_width=tab_width)
    pad = max(0, width - w)
    if align == "right":
        return (" " * pad) + clipped
    if align == "center":
        left = pad // 2
        right = pad - left
        return (" " * left) + clipped + (" " * right)
    return clipped + (" " * pad)


@dataclass(frozen=True)
class WrappedRow:
    """One visual terminal row derived from a logical line."""

    text: str
    start_idx: int
    end_idx: int
    logical_line: int
    display_width: int


@dataclass(frozen=True)
class WrappedLayout:
    """Visual wrapped lines plus bidirectional cursor mapping."""

    rows: list[WrappedRow]
    cursor_row: int
    cursor_col: int
    cursor_idx: int
    text: str
    tab_width: int = TAB_WIDTH

    def cursor_index_at(self, visual_row: int, target_vcol: int) -> int:
        """Map a visual (row, column) position back to the closest codepoint index."""
        if not self.rows:
            return 0
        row_i = max(0, min(visual_row, len(self.rows) - 1))
        row = self.rows[row_i]
        if target_vcol <= 0:
            return row.start_idx
        col = 0
        idx = row.start_idx
        while idx < row.end_idx:
            ch = self.text[idx]
            cw = char_width(ch, tab_width=self.tab_width)
            # Snap to this char if click/move is within its left half, else advance past it
            if col + cw > target_vcol:
                if target_vcol - col >= cw / 2 and idx + 1 <= row.end_idx:
                    return idx + 1
                return idx
            col += cw
            idx += 1
        return row.end_idx


def wrap_lines_with_cursor(
    text: str,
    max_width: int,
    cursor_idx: int = 0,
    tab_width: int = TAB_WIDTH,
) -> WrappedLayout:
    """Soft-wrap `text` into visual rows of display width <= `max_width` and map `cursor_idx`."""
    width = max(1, max_width)
    clamped_cursor = max(0, min(cursor_idx, len(text)))
    rows: list[WrappedRow] = []

    n = len(text)
    idx = 0
    logical_line = 0

    row_start = 0
    row_chars: list[str] = []
    row_width = 0

    cursor_row = 0
    cursor_col = 0
    cursor_placed = False

    while idx < n:
        ch = text[idx]
        if ch == "\n":
            if not cursor_placed and idx == clamped_cursor:
                cursor_row = len(rows)
                cursor_col = row_width
                cursor_placed = True
            rows.append(
                WrappedRow(
                    text="".join(row_chars),
                    start_idx=row_start,
                    end_idx=idx,
                    logical_line=logical_line,
                    display_width=row_width,
                )
            )
            idx += 1
            logical_line += 1
            row_start = idx
            row_chars = []
            row_width = 0
            continue

        display_str = " " * tab_width if ch == "\t" else ch
        cw = char_width(ch, tab_width=tab_width)
        # Control chars (except \t/\n) are invisible
        if cw == 0 and ch != "\t" and (ord(ch) < 32 or 0x7F <= ord(ch) < 0xA0):
            display_str = ""

        # Wrap before placing character if it would exceed max_width (and row isn't empty)
        if row_width > 0 and row_width + cw > width:
            rows.append(
                WrappedRow(
                    text="".join(row_chars),
                    start_idx=row_start,
                    end_idx=idx,
                    logical_line=logical_line,
                    display_width=row_width,
                )
            )
            row_start = idx
            row_chars = []
            row_width = 0

        if not cursor_placed and idx == clamped_cursor:
            cursor_row = len(rows)
            cursor_col = row_width
            cursor_placed = True

        row_chars.append(display_str)
        row_width += cw
        idx += 1

    # Flush final row (also handles empty string and trailing newline)
    if not cursor_placed:
        cursor_row = len(rows)
        cursor_col = row_width
    rows.append(
        WrappedRow(
            text="".join(row_chars),
            start_idx=row_start,
            end_idx=n,
            logical_line=logical_line,
            display_width=row_width,
        )
    )

    return WrappedLayout(
        rows=rows,
        cursor_row=cursor_row,
        cursor_col=cursor_col,
        cursor_idx=clamped_cursor,
        text=text,
        tab_width=tab_width,
    )
