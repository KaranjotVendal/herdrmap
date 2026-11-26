from __future__ import annotations


class HerdrmapError(Exception):
    """Base of every error herdrmap raises on purpose."""


class HostError(HerdrmapError):
    """The terminal host could not be read: missing, failed, timed out or sent bad output."""


class SelectorNotFoundError(HerdrmapError):
    """No project label, session address or session name matches the selector."""


class AmbiguousSelectorError(HerdrmapError):
    """The selector is the label of more than one project, or the exact name of more than one
    session (for example a live session and a finished one); `candidates` lists them."""

    def __init__(self, selector: str, candidates: list[str]) -> None:
        super().__init__(f"{selector!r} matches more than one project or session")
        self.selector = selector
        self.candidates = candidates


class HostWriteError(HerdrmapError):
    """The terminal host refused or failed a change (setting links, starting a terminal)."""


class LinkRefusedError(HerdrmapError):
    """A link or start that herdrmap will not make: it would form a cycle, or a side is not a
    live agent session."""


class InvalidFolderError(HerdrmapError):
    """A folder given on the command line that cannot be used where it is meant to be used."""
