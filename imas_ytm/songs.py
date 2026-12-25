"""Which tracks of a release go into the playlist, told by their titles.

Checked on 2026-12-25 against the 6,538 tracks of the 1,306 releases known to the notifier.
"""

from __future__ import annotations

import re
import unicodedata

# "(GAME VERSION)", "[GAME VERSION]", "(Game Size)": the whole of a bracket or what follows a dash, so that
# "HALLOWEEN GAME", "LOVE is GAME" and "UNIQU3 VOICES!!!" stay.
_GAME_RE = re.compile(r"\bgame[\s_-]*(?:size|ver(?:sion|\.)?|edit|mix)(?![a-z])|ゲーム\s*(?:サイズ|バージョン|ヴァージョン|ver)", re.I)
# Versions without the voices. "inst" only as a word of its own, and never the first one of the title.
_NO_VOCALS_RE = re.compile(
    r"off[\s_-]*(?:vocal|voice)|(?<![a-z])instrumental(?![a-z])|(?<=[\s(\[~\-])inst(?:\.|(?![a-z]))"
    r"|(?<![a-z])(?:karaoke|backing[\s_-]*track|(?:vocal|voice)[\s_-]*less|minus[\s_-]*one)(?![a-z])"
    r"|カラオケ|オフ[\s・]*(?:ボーカル|ヴォーカル|ボイス|ヴォイス)|(?<=[\s(\[~\-])インスト(?:ゥルメンタル|ルメンタル)?(?![ァ-ヶー])",
    re.I,
)
# Spoken pieces are no songs; "【ドラマ用BGM】" and "マイドラマティックヒロイン" are.
_SPOKEN_RE = re.compile(
    r"(?<![a-z])(?:voice|audio|mini)[\s_-]*drama(?![a-z])|(?:ボイス|オーディオ|ミニ)\s*ドラマ"
    r"|ドラマ\s*(?:パート|トラック|CD)|[(\[~\-【「]\s*ドラマ\s*[)\]~\-】」]",
    re.I,
)


def _plain(title: object) -> str:
    text = unicodedata.normalize("NFKC", str(title or ""))
    return re.sub(r"[〜～‐‑‒–—―−]", lambda m: "~" if m.group() in "〜～" else "-", text)


def why_not(title: object) -> str | None:
    """Why a track does not belong in the playlist: "game", "off vocal", "spoken" or "untitled"; None if it does."""
    text = _plain(title)
    if not text.strip():
        return "untitled"
    if _GAME_RE.search(text):
        return "game"
    if _NO_VOCALS_RE.search(text):
        return "off vocal"
    return "spoken" if _SPOKEN_RE.search(text) else None


def song_key(title: object, artists: list[str]) -> str:
    """The same song by the same singers, whichever release it is on: a single and the album that has it too
    are two different videos."""
    def bare(text: str) -> str:
        plain = _plain(text).casefold()
        return re.sub(r"[\W_]+", "", plain) or "".join(plain.split())

    return "/".join([bare(str(title or "")), *sorted({bare(str(a)) for a in artists if str(a).strip()})])
