"""Conservative recognition of whole acknowledgements in untrusted review text."""

import re
import unicodedata


# Presentation is independent of the vocabulary. Only unwrap markup around
# content. Preserve code, link destinations, operators and unrecognized words.
_BLOCK = re.compile(r"(?m)^[ \t]*(?:[-*+]|\d{1,9}[.)]|#{1,6})[ \t]+(?:\[[xX]\][ \t]+)?(?=\S)")
_EMPHASIS = re.compile(r"(?<!\w)(\*{1,3}|_{1,3})(?=\S)([^*_\n]{1,256}?)(?<!\s)\1(?!\w)")
_SHORTCODE = re.compile(r"(?<!\w):(?:[+-]1|[a-z][a-z0-9_+-]{0,63}):(?!\w)", re.I)
_EMOJI = re.compile(r"[\U0001F1E6-\U0001FAFF\u2600-\u27BF\u2B50\uFE0F\u200D]+")
_SEPARATORS = str.maketrans({c: " " for c in ".,:;!?…–—，。！？、：；"})

_ENGLISH = re.compile(
    r"(?:lgtm|looks good(?: to me)?|approved?|ok(?:ay)?|"
    r"thanks?(?: you)?(?: (?:very|so) much| a (?:lot|bunch|ton))?"
    r"(?: for (?:(?:the |your )?(?:fix(?:es)?|updates?|changes?|help|work)|fixing (?:this|it)))?|"
    r"great(?: job| work)?|nice(?: work)?|ship it|done|resolved|fixed)(?![a-z0-9_])"
)
_CHINESE = re.compile(
    r"收到|已阅|同意|赞同?|(?:非常|十分)?(?:谢谢|感谢)(?:你|您|修复|修改|更新|了)?|"
    r"辛苦了?|没问题|没有问题|通过|已解决|已修复|可以合并|支持|好的?"
)


def acknowledgement(body):
    """Ignore a comment only if all of its content is a reaction or acknowledgement."""
    text = unicodedata.normalize("NFKC", body).casefold()
    text = _EMPHASIS.sub(r"\2", _BLOCK.sub("", text))
    # Preserve the fact that a reaction was present even next to punctuation.
    text = _EMOJI.sub(" +1 ", _SHORTCODE.sub(" +1 ", text))
    if not text.strip():
        return True
    # Do not discard standalone punctuation suggestions or arithmetic changes.
    text = " ".join(text.translate(_SEPARATORS).split())
    if not text:
        return False
    text = text.replace(" - ", " ")
    pos = 0
    while pos < len(text):
        if text.startswith(("+1", "-1"), pos):
            pos += 2
        else:
            match = _ENGLISH.match(text, pos) or _CHINESE.match(text, pos)
            if match is None:
                return False
            pos = match.end()
        if text.startswith(" ", pos):
            pos += 1
    return True
