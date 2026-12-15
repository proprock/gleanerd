"""Deterministic repeats and the same-channel rule, before any model comparison."""

import io
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from gleanerd.config import ComparisonSettings, Config, ConfigError
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import Source, open_database, save_publication, save_source

_NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
_CONFIG = Config(
    sources={
        "alpha": {"processing": "local"},
        "beta": {"processing": "local"},
    },
)
_BODY = (
    "AR-117 telescope opens at North Ridge observatory.\n"
    "The two metre mirror saw first light on Tuesday night, "
    "and the team plans public tours in May."
)


class _Endpoint:
    """Count model comparisons; always propose a repeat of the first candidate."""

    def __init__(self):
        self.comparisons = []

    def open(self, request, *, timeout):
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        if "first" in data:
            result = {"same_event": True}
        else:
            incoming = data["incoming"]
            candidate = data["candidates"][0]
            self.comparisons.append(incoming["text"])
            result = {
                "decision": "repeat",
                "story_id": candidate["story_id"],
                "publication_ids": [
                    incoming["publication_id"],
                    candidate["publication_id"],
                ],
            }
        return io.BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(result)}}]}
            ).encode()
        )


@pytest.fixture
def setup(tmp_path):
    endpoint = _Endpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("alpha", "telegram", "1001"))
        save_source(db, Source("beta", "telegram", "1002"))
        yield db, client, endpoint


def _post(db, client, source, number, text, *, config=_CONFIG, minutes=0, **extra):
    now = _NOW + timedelta(minutes=minutes)
    channel = "1001" if source == "alpha" else "1002"
    save_publication(
        db,
        Publication(
            source,
            str(number),
            text,
            now,
            f"https://t.me/c/{channel}/{number}",
            **extra,
        ),
    )
    assert process_batch(db, config, client, now=now, limit=10).processed == 1


def _stories(db):
    rows = db.execute(
        """SELECT group_concat(p.native_id) FROM story_sources s
        JOIN publications p ON p.id = s.publication_id
        GROUP BY s.story_id ORDER BY min(p.id)"""
    )
    return [tuple(row) for row in rows]


def test_repost_with_a_changed_closing_link_joins_without_model(setup):
    db, client, endpoint = setup
    _post(db, client, "alpha", 1, _BODY + "\nDetails: https://one.example.org/a @alpha")
    _post(
        db,
        client,
        "beta",
        2,
        "📢 " + _BODY + "\nDetails: https://two.example.org/b @beta",
        minutes=5,
    )

    assert _stories(db) == [("1,2",)]
    assert endpoint.comparisons == []


def test_short_posts_with_different_links_are_left_to_the_model(setup):
    db, client, endpoint = setup
    _post(db, client, "alpha", 1, "New AR-117 video: https://video.example.org/a")
    _post(
        db,
        client,
        "beta",
        2,
        "New AR-117 video: https://video.example.org/b",
        minutes=5,
    )

    assert endpoint.comparisons == ["New AR-117 video: https://video.example.org/b"]


def test_same_opening_with_a_different_body_is_left_to_the_model(setup):
    db, client, endpoint = setup
    first_line = _BODY.splitlines()[0]
    other = (
        first_line
        + "\nA visitor centre and a café will open next year, says the director."
    )
    _post(db, client, "alpha", 1, _BODY)
    _post(db, client, "beta", 2, other, minutes=5)

    assert endpoint.comparisons == [other]


def test_same_channel_post_with_another_opening_starts_its_own_story(setup):
    db, client, endpoint = setup
    _post(db, client, "alpha", 1, _BODY)
    _post(
        db,
        client,
        "alpha",
        2,
        "Our series on the AR-117 telescope continues: how the North Ridge "
        "observatory mirror was polished before first light.",
        minutes=5,
    )

    assert _stories(db) == [("1",), ("2",)]
    assert endpoint.comparisons == []


def test_same_channel_post_with_the_same_opening_is_still_compared(setup):
    db, client, endpoint = setup
    first_line = _BODY.splitlines()[0]
    other = (
        first_line
        + "\nUpdate: tours are postponed to June because of snow on the road."
    )
    _post(db, client, "alpha", 1, _BODY)
    _post(db, client, "alpha", 2, other, minutes=5)

    assert endpoint.comparisons == [other]
    assert _stories(db) == [("1,2",)]


def test_other_channel_post_with_another_opening_is_still_compared(setup):
    db, client, endpoint = setup
    other = (
        "Our series on the AR-117 telescope continues: how the North Ridge "
        "observatory mirror was polished before first light."
    )
    _post(db, client, "alpha", 1, _BODY)
    _post(db, client, "beta", 2, other, minutes=5)

    assert endpoint.comparisons == [other]


def test_forward_of_a_later_story_member_joins_without_model(setup):
    db, client, endpoint = setup
    retelling = (
        "North Ridge has a new two metre telescope, AR-117, and it already "
        "took its first pictures of the sky on Tuesday."
    )
    _post(db, client, "alpha", 1, _BODY)
    _post(db, client, "beta", 2, retelling, minutes=5)
    _post(
        db,
        client,
        "alpha",
        3,
        retelling,
        minutes=10,
        forward_reference="https://t.me/c/1002/2",
    )

    assert _stories(db) == [("1,2,3",)]
    assert endpoint.comparisons == [retelling]


def test_zero_lookback_disables_comparison_with_earlier_stories(setup):
    db, client, endpoint = setup
    config = Config(
        sources=_CONFIG.sources,
        comparison=ComparisonSettings(lookback_hours=0, candidate_limit=2),
    )
    _post(db, client, "alpha", 1, _BODY, config=config)
    _post(db, client, "beta", 2, _BODY, config=config, minutes=5)

    assert _stories(db) == [("1",), ("2",)]
    assert endpoint.comparisons == []


def test_negative_lookback_is_rejected():
    with pytest.raises(ConfigError, match="from 0 to 8760"):
        ComparisonSettings(lookback_hours=-1)


def test_forward_with_other_text_joins_its_original_without_model(setup):
    db, client, endpoint = setup
    _post(db, client, "alpha", 1, _BODY)
    _post(
        db,
        client,
        "beta",
        2,
        "😑",
        minutes=5,
        forward_reference="https://t.me/c/1001/1",
    )

    assert _stories(db) == [("1,2",)]
    assert endpoint.comparisons == []


def test_original_arriving_after_its_forward_joins_without_model(setup):
    db, client, endpoint = setup
    retelling = (
        "North Ridge has a new two metre telescope, AR-117, and it already "
        "took its first pictures of the sky on Tuesday."
    )
    _post(db, client, "alpha", 1, _BODY)
    _post(
        db,
        client,
        "alpha",
        2,
        retelling,
        minutes=5,
        forward_reference="https://t.me/c/1002/7",
    )
    _post(db, client, "beta", 7, retelling + " Photos inside.", minutes=10)

    assert _stories(db) == [("1,2,7",)]
    assert endpoint.comparisons == [retelling]
