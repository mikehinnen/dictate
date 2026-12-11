"""
Plain string rules applied to a transcript between Whisper and the paste.

No model and no AppKit in here, so every function can be called from any
thread and tried in a REPL.

The phrase lists and the rules are ported from Blitztext
(https://github.com/cmagnussen/blitztext-app, MIT License, Copyright (c) 2026
Blitztext contributors), see THIRD_PARTY_NOTICES.md.
"""

from __future__ import annotations

import re

# ============================================================================
# Invented text
# ============================================================================

# Credits and sign-offs from Whisper's training data. Nobody dictates these,
# so a transcript that is nothing but one of them is dropped, and one at the
# end of a transcript is cut off. Stored as phrase_key() output.
CREDITS: frozenset[str] = frozenset({
    "untertitel im auftrag des zdf",
    "untertitel im auftrag des zdf für funk",
    "untertitelung im auftrag des zdf",
    "untertitelung des zdf",
    "untertitel des zdf",
    "untertitel der amara org community",
    "untertitel von der amara org community",
    "untertitel von amara org",
    "untertitel von stephanie geiges",
    "copyright wdr",
    "copyright swr",
    "vielen dank fürs zuschauen",
    "vielen dank für s zuschauen",
    "danke fürs zuschauen",
    "danke für s zuschauen",
    "abonniert den kanal",
    "bitte abonnieren",
    "abonniere meinen kanal",
    "subtitles by the amara org community",
    "subtitles by amara org",
    "thanks for watching",
    "thank you for watching",
    "thank you so much for watching",
    "please subscribe",
    "like and subscribe",
    "please like and subscribe",
})

# Short phrases people do say. They only count as invented when the recording
# holds hardly any speech: Whisper writes them on a cough or a click that
# made it through the energy gate.
DOUBTFUL_PHRASES: frozenset[str] = frozenset({
    "vielen dank", "danke", "danke schön", "dankeschön", "tschüss", "tschüs",
    "bis zum nächsten mal", "bis bald", "bis dann", "das war s", "ende",
    "thank you", "thanks", "thank you very much", "you", "bye", "bye bye",
    "okay", "ok", "ja", "hmm", "hm", "mhm",
    "musik", "music", "applaus", "applause", "lachen",
    "swr", "wdr", "zdf", "ard",
})

# Below this longest run of speech (seconds) a doubtful phrase is invented.
# A quick spoken "Ja." is one run of about 0.2 s, a spoken "Vielen Dank."
# well above 0.3 s.
DOUBTFUL_BELOW_SECONDS = 0.3


def phrase_key(text: str) -> str:
    """Lowercased letters and digits, everything else one space, tokens that
    are only digits dropped: "Untertitel im Auftrag des ZDF, 2021." and
    "... ZDF 2017" both become "untertitel im auftrag des zdf"."""
    words = re.findall(r"[^\W_]+", text.lower())
    return " ".join(w for w in words if not w.isdigit())


def _sentence_starts(text: str) -> list[int]:
    """Index 0 and every position after . ! ? or an ellipsis plus whitespace,
    or after a line break. "Amara.org" stays one sentence."""
    starts = [0]
    for m in re.finditer(r"[.!?…](?=\s)|\n", text):
        if m.end() < len(text):
            starts.append(m.end())
    return starts


def strip_trailing_credits(text: str) -> str:
    """Cut credits off the end: "... bis morgen. Untertitel im Auftrag des
    ZDF, 2021." Tries the last one to three sentences as one credit."""
    result = text.strip()
    while result:
        for start in reversed(_sentence_starts(result)[-3:]):
            if phrase_key(result[start:]) in CREDITS:
                result = result[:start].strip()
                break
        else:
            return result
    return result


def drop_invented(text: str, longest_speech_run: float) -> str:
    """The transcript without what Whisper made up. Empty when all of it is a
    credit, or a doubtful phrase on a recording whose longest run of speech
    (seconds, from keep_speech) is too short to have carried it."""
    key = phrase_key(text)
    if not key:
        return text
    if key in CREDITS:
        return ""
    if longest_speech_run < DOUBTFUL_BELOW_SECONDS and key in DOUBTFUL_PHRASES:
        return ""
    return strip_trailing_credits(text)


# ============================================================================
# Fixed replacements
# ============================================================================

_GAP = r"[\s-]+"


def _replacement_key(spoken: str) -> str:
    return " ".join(w for w in re.split(_GAP, spoken.strip().lower()) if w)


class Replacements:
    """Fixed rules: wherever `spoken` appears as whole words, write `written`.

    Case-insensitive. Spaces and hyphens between the spoken words may vary
    ("n acht n", "N-acht-N"). A longer rule wins over a shorter one that
    overlaps it. Unlike Whisper's initial_prompt this works on the whole
    transcript, not just the first 30 s, and it never pulls other words
    towards a term."""

    def __init__(self, rules: tuple[tuple[str, str], ...]) -> None:
        self._written = {_replacement_key(s): w for s, w in rules}
        self._written.pop("", None)
        keys = sorted(self._written, key=len, reverse=True)
        alternatives = "|".join(
            _GAP.join(re.escape(word) for word in key.split(" ")) for key in keys
        )
        self._pattern = (
            re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE)
            if keys else None
        )

    def apply(self, text: str) -> str:
        if self._pattern is None:
            return text
        return self._pattern.sub(
            lambda m: self._written[_replacement_key(m.group())], text
        )
