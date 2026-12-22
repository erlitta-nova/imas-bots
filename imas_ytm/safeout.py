"""Text written to the GitHub Actions log.

Titles and names come from YouTube. The Actions runner executes a log line as a workflow command
(``::add-mask::``, ``::stop-commands::``, ``::error::``) when it starts with ``::`` after leading
whitespace, and in the legacy form ``##[command]data`` anywhere in a line. Its matching is
culture-sensitive, so characters it ignores (zero-width spaces, ...) do not separate anything, and
under a Japanese culture the fullwidth forms of ``#``, ``:`` and ``[`` match the ASCII ones.
"""

from __future__ import annotations

import re

LINE_BREAK_RE = re.compile(r"\r\n|\r|\n|\x0b|\x0c|\x1c|\x1d|\x1e|\x85|\u2028|\u2029")
# Default-ignorable and format characters: invisible, and skipped by culture-sensitive matching.
_IGNORABLE_RE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f"
    "\u3164\ufe00-\ufe0f\ufeff\uffa0\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)


# Look-alikes a culture-sensitive comparison may take for "#", ":" and "[": every code point whose
# NFKC form is one of them (logs only: the Discord payloads keep the titles as they are).
LOOKALIKE_TARGETS = "#:["
_LOOKALIKES = str.maketrans({"\uff03": "#", "\ufe5f": "#", "\uff1a": ":", "\ufe55": ":", "\ufe13": ":",
                             "\uff3b": "[", "\ufe47": "["})


def one_line(text: object) -> str:
    return LINE_BREAK_RE.sub(" ", str(text))


def neutralize(text: str) -> str:
    """No legacy ``##[`` command anywhere in the text (the visible ``# #[`` stays readable)."""
    text = _IGNORABLE_RE.sub("", text).translate(_LOOKALIKES)
    while "##[" in text:
        text = text.replace("##[", "# #[")
    return text


def defuse(text: str) -> str:
    """Text that no runner reads as a workflow command, line by line."""
    lines = LINE_BREAK_RE.split(neutralize(text))
    return "\n".join(f": {line.lstrip()[1:]}" if line.lstrip().startswith("::") else line for line in lines)
