"""Telegram hashtags that name a source or a topic in exported posts."""

import re
import unicodedata

# Telegram ends a hashtag at any character other than a letter, digit or "_".
_WORD = re.compile(r"[^\W_]+")
_TAG = re.compile(r"\w+")
_WORDS = 3


def make_tag(text: str) -> str | None:
    """Join the first words of a name, each capitalized, into a hashtag body.

    Punctuation and emoji are dropped and the first three words kept; the
    owner renames an unfortunate tag. A name without a letter has no tag.
    """
    # NFKC turns styled letters such as "𝐀𝐓𝐎𝐌" into plain ones.
    found = _WORD.findall(unicodedata.normalize("NFKC", text))[:_WORDS]
    tag = "".join(word[0].upper() + word[1:] for word in found)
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
