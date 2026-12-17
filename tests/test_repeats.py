from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.config import Config
from gleanerd.publications import Publication
from gleanerd.storage import (
    PendingPublication,
    Source,
    open_database,
    save_publication,
    save_source,
)

_NOW = datetime(2026, 12, 10, tzinfo=UTC)
_LINK = "https://t.me/c/1234/42"


@pytest.mark.parametrize(
    ("text", "other"),
    [
        ("25 participants", "52 participants"),
        ("25 mg", "25 g"),
        ("Подтвердили", "Не подтвердили"),
        ("Release 2.8", "Release 2.9"),
    ],
)
def test_comparison_key_preserves_meaningful_differences(text, other):
    from gleanerd.processing.repeats import comparison_key

    assert comparison_key(text) != comparison_key(other)


def test_group_leaves_shared_link_and_forward_commentary_for_comparison():
    from gleanerd.processing.repeats import group_exact_copies

    publications = [
        Publication("original", "42", "Confirmed 25 participants.", _NOW, _LINK),
        Publication("report", "17", "Confirmed 52 participants.", _NOW, _LINK),
        Publication(
            "forward",
            "8",
            "Confirmed 25 participants. Looks doubtful.",
            _NOW,
            "https://t.me/forward_example/8",
            forward_reference=_LINK,
        ),
        Publication(
            "repost",
            "9",
            "Confirmed  25\nparticipants.",
            _NOW,
            "https://t.me/repost_example/9",
            forward_reference=_LINK,
        ),
        Publication(
            "copy",
            "10",
            "\tConfirmed 25 participants.",
            _NOW,
            "https://copy.example.org/10",
        ),
    ]
    groups = group_exact_copies(
        PendingPublication(index, 1, publication)
        for index, publication in enumerate(publications, start=1)
    )

    assert [[member.id for member in group] for group in groups] == [
        [1, 4, 5],
        [2],
        [3],
    ]
    assert [member.publication.original_url for member in groups[0]] == [
        _LINK,
        "https://t.me/repost_example/9",
        "https://copy.example.org/10",
    ]


def test_empty_caption_cannot_prove_a_repeat():
    from gleanerd.processing.repeats import group_exact_copies

    items = [
        PendingPublication(
            1, 1, Publication("first", "1", " ", _NOW, forward_reference=_LINK)
        ),
        PendingPublication(
            2, 1, Publication("second", "2", "", _NOW, forward_reference=_LINK)
        ),
    ]

    assert [len(group) for group in group_exact_copies(items)] == [1, 1]


def test_application_cycle_groups_pending_copies_without_sources_configured(tmp_path):
    from gleanerd.app import run_cycle

    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("first", "rss", "https://one.example.org/feed.xml"))
        save_source(db, Source("second", "rss", "https://two.example.org/feed.xml"))
        save_publication(db, Publication("first", "1", "Новый телескоп", _NOW))
        save_publication(db, Publication("second", "2", "Новый\nтелескоп", _NOW))

    assert run_cycle(Config(), data_dir=tmp_path).exact_repeats == 1
