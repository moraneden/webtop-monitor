"""Render Hebrew (and other RTL text) so it reads correctly in a terminal.

Terminals print strictly left-to-right and most do not apply the Unicode
bidirectional algorithm, so logically-ordered Hebrew shows up looking
reversed. ``python-bidi`` reorders a logical string into visual order so it
reads right in a plain LTR console. If the library is missing we fall back to
the raw text instead of crashing.
"""

from __future__ import annotations

import logging

log = logging.getLogger("webtop.display")

_enabled = True
_get_display = None


def configure(enabled: bool) -> None:
    """Call once at startup. When enabled, load python-bidi if available."""
    global _enabled, _get_display
    _enabled = enabled
    _get_display = None
    if not enabled:
        return
    try:
        try:
            from bidi import get_display  # python-bidi >= 0.5
        except ImportError:
            from bidi.algorithm import get_display  # python-bidi < 0.5
        _get_display = get_display
    except ImportError:
        log.warning(
            "python-bidi not installed; Hebrew will print in logical order. "
            "Run: pip install python-bidi"
        )


def _has_rtl(text: str) -> bool:
    # Hebrew (0x590-0x5FF) or Arabic (0x600-0x6FF) ranges.
    return any(0x590 <= ord(ch) <= 0x6FF for ch in text)


def rtl(text: str) -> str:
    """Return ``text`` reordered for visual display in an LTR terminal.

    Leaves pure-Latin strings untouched so numbers and ASCII stay put.
    """
    if not text or not _enabled or _get_display is None or not _has_rtl(text):
        return text
    try:
        return _get_display(text)
    except Exception:  # never let display formatting break a notification
        return text


def rtl_block(text: str) -> str:
    """Apply :func:`rtl` line by line, preserving newlines."""
    return "\n".join(rtl(line) for line in text.split("\n"))
