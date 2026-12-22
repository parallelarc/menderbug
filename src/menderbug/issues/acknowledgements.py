"""Conservative recognition of whole acknowledgements in untrusted review text."""

import re
import unicodedata


# Presentation is independent of the vocabulary. Only unwrap markup around
# content. Preserve code, link destinations, operators and unrecognized words.
_BLOCK = re.compile(r"(?m)^[ \t]*(?:[-*+]|\d{1,9}[.)]|#{1,6})[ \t]+(?:\[[xX]\][ \t]+)?(?=\S)")
_EMPHASIS = re.compile(
    r"(?<!\w)(\*{1,3}|_{1,3})(?=\S)(.{1,256}?)(?<!\s)\1(?!\w)", re.ASCII | re.DOTALL
)
_SHORTCODE = re.compile(r"(?<!\w):(?:[+-]1|[a-z][a-z0-9_+-]{0,63}):(?!\w)", re.ASCII)
_EMOJI = re.compile(r"[\U0001F170-\U0001F7FF\U0001F900-\U0001FAFF\u2600-\u2793➡\u2B50\uFE0F\u200D]+")
_VOTE = re.compile(r"(?<!\S)[+-]1(?!\S)")
_SEPARATORS = str.maketrans({c: " " for c in ".,:;!?…–—，。！？、：；"})
# Normalize directional shortcodes before checking adjacent operands. Colons
# belonging to other shortcodes are decoration, not punctuation operands.
_ARROW = re.compile(r":(?:arrows?_\w+|(?:left|right|up|down|heavy|twisted)\w*_arrows?):")
_REPLACEMENT = re.compile(r"[.,:;!?*+#-]\s*[➡🔀🔁🔂🔃🔄🔙🔚🔛🔜🔝]\ufe0f?\s*[.,:;!?*+#-]")
_HAN_GAP = re.compile(r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])")

_ENGLISH = re.compile(
    r"(?:lgtm|looks good(?: to me)?|approved?|ok(?:ay)?|"
    r"thanks?(?: you)?(?: (?:very|so) much| a (?:lot|bunch|ton))?"
    r"(?: for (?:(?:the |your )?(?:(?:quick )?fix(?:es)?|updates?|changes?|help|work)|fixing (?:this|it)))?|"
    r"great(?: job| work)?|nice(?: work)?|ship it|done|resolved|fixed)(?![a-z0-9_])"
)
_CHINESE = re.compile(
    r"收到|已阅|同意|赞同?|(?:非常|十分)?(?:谢谢|感谢|多谢)(?:你|您)?(?:的?(?:修复|修改|更新))?了?|"
    r"辛苦了?|没问题|没有问题|通过|已解决|已修复|可以合并|支持|好的?"
)


def _unwrap(match):
    # Markdown emphasis can span a soft break and contain another span or
    # a shortcode. Only enter a matched, bounded span and keep all its words.
    return _EMPHASIS.sub(_unwrap, match[2])


def _only_phrases(text):
    """Require every word to belong to a complete acknowledgement."""
    pos = 0
    while pos < len(text):
        match = _ENGLISH.match(text, pos) or _CHINESE.match(text, pos)
        if match is None:
            return False
        pos = match.end()
        if text.startswith(" ", pos):
            pos += 1
    return True


def acknowledgement(body):
    """Classify the entire comment. Unknown words and code always need a look."""
    if not body.strip():
        return True
    if "`" in body:
        return False
    # Keep pictographs such as 🆒 intact when folding compatibility forms.
    text = re.sub(r"[^\U0001F170-\U0001FAFF]+", lambda m: unicodedata.normalize("NFKC", m[0]), body).casefold()
    # Check both operands before a leading wildcard can become a list marker.
    text = _EMPHASIS.sub(_unwrap, text)
    text = _SHORTCODE.sub(lambda m: "➡" if _ARROW.fullmatch(m[0]) else "🎉", text)
    if _REPLACEMENT.search(text):
        return False
    text, emoji = _EMOJI.subn(" ", _BLOCK.sub("", text))
    text = text.translate(_SEPARATORS)
    text, votes = _VOTE.subn(" ", text)
    # A single +1 or -1 can be a vote. Two values may be a replacement,
    # regardless of how the author drew the separator between them.
    if votes > 1 or any(c.isnumeric() for c in text):
        return False
    text = " ".join(text.split()).replace(" - ", " ")
    if not text:
        return bool(emoji or votes)
    # A decoration is a word boundary in English, but may split a single
    # Chinese word. Join only adjacent Han characters, never code or numbers.
    return _only_phrases(_HAN_GAP.sub("", text))
