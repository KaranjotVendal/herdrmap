from __future__ import annotations

import pytest

from herdrmap.utils.text import aligned_rows, display_width, fit_cells, terminal_safe


@pytest.mark.parametrize(
    "text, expected",
    [
        ("acme-lead", "acme-lead"),
        ("stream-\x1b[31mred\x1b[0m", "stream-\\x1b[31mred\\x1b[0m"),
        ("multi\nline", "multi\\nline"),
        ("carriage\rreturn", "carriage\\rreturn"),
        ("tab\tbed", "tab\\tbed"),
        ("bell\x07 null\x00", "bell\\x07 null\\x00"),
        ("delete\x7f", "delete\\x7f"),
        ("c1 \x9b31m next-line \x85", "c1 \\x9b31m next-line \\x85"),
        ("C:\\path\\kept", "C:\\path\\kept"),
        ("admin\u202etxt.exe", "admin\\u202etxt.exe"),
        ("\u2066isolated\u2069 \u202atext\u202c", "\\u2066isolated\\u2069 \\u202atext\\u202c"),
        ("hid\u200bden\u200c \u200e\u200f", "hid\\u200bden\\u200c \\u200e\\u200f"),
        ("\ufeffbom \u061carabic-mark", "\\ufeffbom \\u061carabic-mark"),
        (
            "soft\u00adhyphen \u2060word-joiner \u00ad",
            "soft\\u00adhyphen \\u2060word-joiner \\u00ad",
        ),
        ("line\u2028para\u2029", "line\\u2028para\\u2029"),
        ("tag\U000e0067\U000e007f \U000e0002", "tag\\U000e0067\\U000e007f \\U000e0002"),
        (
            "family \U0001f468\u200d\U0001f469\u200d\U0001f467",
            "family \U0001f468\u200d\U0001f469\u200d\U0001f467",
        ),
        ("漢字 café 🚀", "漢字 café 🚀"),
    ],
    ids=[
        "plain",
        "esc",
        "lf",
        "cr",
        "tab",
        "other-c0",
        "del",
        "c1",
        "backslash",
        "rlo",
        "isolates-and-embedding",
        "zero-width-and-marks",
        "bom-and-alm",
        "other-cf",
        "line-and-paragraph-separators",
        "tag-block",
        "zwj-kept",
        "printable",
    ],
)
def test_terminal_safe_escapes_every_control_character(text: str, expected: str) -> None:
    assert terminal_safe(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("acme", 4),
        ("漢字", 4),
        ("\uff46\uff55\uff4c\uff4c", 8),
        ("🚀", 2),
        ("cafe\u0301", 4),
        ("zero\u200bwidth", 15),
        ("\u2764\ufe0f", 2),
        ("#\ufe0f\u20e3", 2),
        ("\U0001f468\u200d\U0001f469\u200d\U0001f467", 2),
        ("\u2764\ufe0f\u200d\U0001f525 hot", 6),
        ("a\u200db", 2),
        ("esc\x1b", 7),
    ],
    ids=[
        "ascii",
        "cjk",
        "fullwidth",
        "emoji",
        "combining-mark",
        "zero-width-space-shown-escaped",
        "emoji-presentation",
        "keycap",
        "zwj-family",
        "zwj-with-presentation",
        "zwj-between-letters",
        "escape-counts-its-length",
    ],
)
def test_display_width_counts_terminal_cells(text: str, expected: int) -> None:
    assert display_width(text) == expected


@pytest.mark.parametrize(
    "text, max_cells, expected",
    [
        ("short", 10, "short"),
        ("exactly-ten", 11, "exactly-ten"),
        ("a" * 300, 40, "a" * 39 + "\u2026"),
        ("漢" * 30, 40, "漢" * 19 + "\u2026"),
        ("ab漢cd", 4, "ab\u2026"),
        ("cafe\u0301-latte", 5, "cafe\u0301\u2026"),
        ("ab\x1bcdef", 5, "ab\u2026"),
        ("ab\x1bcdef", 7, "ab\\x1b\u2026"),
        ("ab\u202ecdef", 6, "ab\u2026"),
        ("x\n", 2, "x\u2026"),
        ("ab\U0001f468\u200d\U0001f469\u200d\U0001f467cd", 4, "ab\u2026"),
        (
            "ab\U0001f468\u200d\U0001f469\u200d\U0001f467cd",
            5,
            "ab\U0001f468\u200d\U0001f469\u200d\U0001f467\u2026",
        ),
        ("ab\u200d", 1, "\u2026"),
    ],
    ids=[
        "fits",
        "fits-exactly",
        "long-ascii",
        "cjk-never-split",
        "wide-at-the-edge",
        "marks-kept",
        "escape-dropped-whole",
        "escape-kept-whole",
        "unicode-escape-dropped-whole",
        "named-escape-dropped-whole",
        "zwj-sequence-dropped-whole",
        "zwj-sequence-kept-whole",
        "no-dangling-zwj",
    ],
)
def test_fit_cells_cuts_with_an_ellipsis(text: str, max_cells: int, expected: str) -> None:
    fitted = fit_cells(text, max_cells)

    assert fitted == expected
    assert display_width(fitted) <= max_cells
    assert not fitted.removesuffix("\u2026").endswith("\u200d")


def test_aligned_rows_pad_by_display_width() -> None:
    rows = [["漢字", "x"], ["🚀", "y"], ["cafe\u0301", "z"]]

    lines = aligned_rows(rows)

    assert [display_width(line) for line in lines] == [7, 7, 7]
    assert lines == ["漢字  x", "🚀    y", "cafe\u0301  z"]
