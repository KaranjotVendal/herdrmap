from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field

ELLIPSIS = "\u2026"
COLUMN_GAP = "  "
# The escapes terminal_safe writes for the control characters people know by name.
_NAMED_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
_C1_FIRST = 0x80
_C1_LAST = 0x9F
_DELETE = 0x7F
_SPACE = 0x20
_BMP_LAST = 0xFFFF
_ZERO_WIDTH_JOINER = "\u200d"
_EMOJI_PRESENTATION = "\ufe0f"
# Invisible characters that could reorder or hide text in a terminal: every format character
# (Cf: zero-width space and non-joiner, bidi marks, embeddings, overrides and isolates, the byte
# order mark, the soft hyphen, tags) and the line and paragraph separators (Zl, Zp). The
# zero-width joiner (U+200D) is left alone: emoji sequences need it, and it neither reorders
# nor hides text.
_ESCAPED_CATEGORIES = frozenset({"Cf", "Zl", "Zp"})
# The tag block, escaped whole (its unassigned code points too).
_TAG_FIRST = 0xE0000
_TAG_LAST = 0xE007F
# Unicode categories drawn with no width of their own: nonspacing and enclosing marks
# (combining accents, variation selectors).
_ZERO_WIDTH_CATEGORIES = frozenset({"Mn", "Me"})
_WIDE_EAST_ASIAN_WIDTHS = frozenset({"W", "F"})


def _needs_escape(character: str) -> bool:
    code = ord(character)
    if code < _SPACE or code == _DELETE or _C1_FIRST <= code <= _C1_LAST:
        return True
    if _TAG_FIRST <= code <= _TAG_LAST:
        return True
    return (
        character != _ZERO_WIDTH_JOINER and unicodedata.category(character) in _ESCAPED_CATEGORIES
    )


def _escape(character: str) -> str:
    named = _NAMED_ESCAPES.get(character)
    if named is not None:
        return named
    code = ord(character)
    if code <= _C1_LAST:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}" if code <= _BMP_LAST else f"\\U{code:08x}"


def terminal_safe(text: str) -> str:
    """`text` with every character that could steer or hide itself in a terminal written as a
    visible escape. C0 and C1 control characters and DEL: a line feed, carriage return and tab
    become \\n, \\r and \\t, any other one \\xNN (ESC is \\x1b). Format characters (category
    Cf: bidi controls, zero-width characters, U+FEFF, U+00AD), U+2028, U+2029 and the tag block
    U+E0000 to U+E007F become \\uXXXX (or \\UXXXXXXXX). Everything else, a backslash and the
    zero-width joiner included, is left as it is."""
    if not any(_needs_escape(character) for character in text):
        return text
    return "".join(
        _escape(character) if _needs_escape(character) else character for character in text
    )


def _base_width(character: str) -> int:
    if unicodedata.category(character) in _ZERO_WIDTH_CATEGORIES:
        return 0
    if character == _ZERO_WIDTH_JOINER:
        return 0
    return 2 if unicodedata.east_asian_width(character) in _WIDE_EAST_ASIAN_WIDTHS else 1


@dataclass
class _Cluster:
    # What a terminal draws as one unit: an escape (never split, never joined to anything), or
    # a character with the marks after it, a U+FE0F, and characters joined to it by U+200D.
    text: str
    escaped: bool = False
    base_widths: list[int] = field(default_factory=list)
    emoji: bool = False
    awaiting_join: bool = False

    @property
    def width(self) -> int:
        if self.escaped:
            return len(self.text)
        # An emoji (wide, or shown as one by U+FE0F) with whatever it joins is one 2-cell glyph.
        return 2 if self.emoji else sum(self.base_widths)


def _clusters(text: str) -> list[_Cluster]:
    clusters: list[_Cluster] = []
    for character in text:
        if _needs_escape(character):
            clusters.append(_Cluster(text=_escape(character), escaped=True))
            continue
        last = clusters[-1] if clusters and not clusters[-1].escaped else None
        attaches = character in {_ZERO_WIDTH_JOINER, _EMOJI_PRESENTATION} or (
            unicodedata.category(character) in _ZERO_WIDTH_CATEGORIES
        )
        if last is not None and (attaches or last.awaiting_join):
            last.text += character
            if character == _EMOJI_PRESENTATION:
                last.emoji = True
            elif last.awaiting_join and not attaches:
                last.base_widths.append(_base_width(character))
            last.awaiting_join = character == _ZERO_WIDTH_JOINER
            continue
        width = _base_width(character)
        clusters.append(
            _Cluster(
                text=character,
                base_widths=[width],
                emoji=width == 2,
                awaiting_join=character == _ZERO_WIDTH_JOINER,
            )
        )
    return clusters


def display_width(text: str) -> int:
    """The terminal cells `text` takes as terminal_safe prints it: East Asian wide and
    fullwidth characters take two, a character followed by U+FE0F two, an emoji ZWJ sequence
    two in all, combining marks none, everything else one, and an escape its length."""
    return sum(cluster.width for cluster in _clusters(text))


def fit_cells(text: str, max_cells: int) -> str:
    """`text` made terminal_safe and cut to at most `max_cells` display cells, ending in an
    ellipsis when it was cut. Cuts only between whole clusters: never inside an escape, a wide
    character or a ZWJ sequence, and never between a character and its marks."""
    clusters = _clusters(text)
    if sum(cluster.width for cluster in clusters) <= max_cells:
        return "".join(cluster.text for cluster in clusters)
    budget = max_cells - 1
    kept: list[str] = []
    used = 0
    for cluster in clusters:
        if used + cluster.width > budget:
            break
        kept.append(cluster.text)
        used += cluster.width
    return "".join(kept) + ELLIPSIS


def pad_cells(text: str, width: int) -> str:
    """`text` followed by spaces up to `width` display cells (ljust by display width)."""
    return text + " " * max(width - display_width(text), 0)


def aligned_rows(rows: list[list[str]]) -> list[str]:
    """Each row's cells padded to their column's widest cell in display cells, joined by
    COLUMN_GAP, with trailing space dropped. Every row has the same number of cells."""
    widths = [max(display_width(cell) for cell in column) for column in zip(*rows, strict=True)]
    return [
        COLUMN_GAP.join(
            pad_cells(cell, width) for cell, width in zip(row, widths, strict=True)
        ).rstrip()
        for row in rows
    ]
