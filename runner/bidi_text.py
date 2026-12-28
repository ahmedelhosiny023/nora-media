"""Put Arabic back into logical order after it has been read out of a PDF.

A PDF stores glyphs where they were drawn, not in the order they are read. A
renderer that lays out Arabic right to left writes the glyphs left to right
across the page, so reading the characters back in drawing order gives the line
mirrored: the letters inside each word come out reversed, and the sentence
starts at the full stop.

This module walks a line back to logical order. It is not a full implementation
of the Unicode bidi algorithm: it handles the case a text extraction actually
produces, which is one line in visual order, with right-to-left runs, numbers
and Latin words mixed in.
"""
import unicodedata

_STRONG_RTL = ("R", "AL", "AN")
_STRONG_LTR = ("L", "EN")


def _cls(ch):
    b = unicodedata.bidirectional(ch)
    if b in _STRONG_RTL:
        return "R"
    if b in _STRONG_LTR:
        return "L"
    return "N"


def has_rtl(text):
    return any(unicodedata.bidirectional(ch) in ("R", "AL") for ch in text)


def _reverse_word(word):
    """One word from drawing order to reading order.

    A word with right-to-left letters in it comes back mirrored, so its
    characters are reversed. A word of digits or Latin letters was drawn left to
    right even inside an Arabic line, so it is already in reading order and is
    left alone: that is what keeps 2026 from becoming 6202.
    """
    if not has_rtl(word):
        return word
    return word[::-1]


def visual_to_logical(line):
    """A line in drawing order back to reading order."""
    if not line or not has_rtl(line):
        return line
    words = [_reverse_word(w) for w in line.split(" ") if w]
    words.reverse()
    return " ".join(words)


_PUNCT = ".,:;!?،؛؟…"


def document_looks_visual(lines):
    """Decide once per document whether its text was stored in drawing order.

    A right-to-left sentence read in drawing order begins with the full stop that
    should end it. That is a cheap and reliable tell, and it is decided over the
    whole document so a line without punctuation is not guessed on its own.
    """
    visual = 0
    logical = 0
    for line in lines:
        s = line.strip()
        if len(s) < 2 or not has_rtl(s):
            continue
        starts = s[0] in _PUNCT
        ends = s[-1] in _PUNCT
        if starts and not ends:
            visual += 1
        elif ends and not starts:
            logical += 1
    return visual > logical
