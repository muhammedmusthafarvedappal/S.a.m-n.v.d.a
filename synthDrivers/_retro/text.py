# -*- coding: utf-8 -*-
"""Text preparation for SAM: numbers as words, pieces of a length SAM can speak."""
import re

_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
         "seventeen eighteen nineteen").split()
_TENS = "x x twenty thirty forty fifty sixty seventy eighty ninety".split()
_BIG = ((10 ** 9, "billion"), (10 ** 6, "million"), (1000, "thousand"))


def number_words(n):
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("" if n % 10 == 0 else " " + _ONES[n % 10])
    if n < 1000:
        return _ONES[n // 100] + " hundred" + ("" if n % 100 == 0 else " " + number_words(n % 100))
    for size, name in _BIG:
        if n >= size:
            rest = n % size
            return number_words(n // size) + " " + name + ("" if rest == 0 else " " + number_words(rest))
    return str(n)


def expand_numbers(text):
    def sub(m):
        s = m.group(0)
        if len(s) > 12:
            return " ".join(_ONES[int(c)] for c in s)               # a very long number: digit by digit
        return number_words(int(s))
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)                     # 1,000 -> 1000
    text = re.sub(r"(\d+)\.(\d+)", lambda m: m.group(1) + " point " + " ".join(m.group(2)), text)
    return re.sub(r"\d+", sub, text)


def take(text, max_chars=190):
    """(piece, rest): the next piece of at most max_chars, cut at a sentence end, a comma or a space."""
    text = text.strip()
    if len(text) <= max_chars:
        return text, ""
    window = text[:max_chars + 1]
    cut = -1
    for pos in range(len(window) - 1, 20, -1):
        if window[pos - 1] in ".!?;:\n":
            cut = pos
            break
    if cut < 0:
        for pos in range(len(window) - 1, 20, -1):
            if window[pos - 1] == ",":
                cut = pos
                break
    if cut < 0:
        sp = window.rfind(" ", 20)
        cut = sp if sp > 0 else max_chars
    return text[:cut].strip(), text[cut:].strip()
