"""Telegram hashtags that name a source or a topic in exported posts."""

import re
import unicodedata

# Telegram ends a hashtag at any character other than a letter, digit or "_".
_WORD = re.compile(r"[^\W_]+")
_TAG = re.compile(r"\w+")
# Two words always; a third only if the tag stays this short.
_THIRD_WORD_LENGTH = 15


def make_tag(text: str) -> str | None:
    """Join the first words of a name, each capitalized, into a hashtag body.

    Punctuation and emoji are dropped. The first two words are kept, and a
    third one while the tag stays short. A name without a letter has no tag.
    """
    # NFKC turns styled letters such as "𝐀𝐓𝐎𝐌" into plain ones.
    found = _WORD.findall(unicodedata.normalize("NFKC", text))[:3]
    words = [word[0].upper() + word[1:] for word in found]
    tag = "".join(words[:2])
    if len(words) == 3 and len(tag + words[2]) <= _THIRD_WORD_LENGTH:
        tag += words[2]
    return tag if any(char.isalpha() for char in tag) else None


def normalize_tag(value: str) -> str:
    """Validate a tag the owner chose; a leading "#" is optional."""
    tag = value.strip().removeprefix("#")
    if not _TAG.fullmatch(tag) or not any(char.isalpha() for char in tag):
        raise ValueError(
            f"'{value}' is not a Telegram hashtag: use letters, digits and "
            "underscores, with at least one letter."
        )
    return tag
