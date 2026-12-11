from contextlib import closing
from datetime import UTC, datetime

from gleanerd.config import load_config
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import Source, open_database, save_publication, save_source

_NOW = datetime(2026, 12, 10, 10, tzinfo=UTC)


def test_profile_exception_and_topic_priority_change_saved_selection(tmp_path):
    from gleanerd.preferences import select_stories
    from gleanerd.storage import story_selections

    profile_path = tmp_path / "profile.toml"
    rules = """
        [topics.tech]
        priority = 2
        terms = ["operating system", "pricing change"]
        [topics.business]
        priority = 1
        terms = ["operating system", "pricing change"]
        [interests]
        include = ["operating system"]
        exclude = ["advertising"]
        exceptions = ["pricing change"]
        [export.telegram.channels]
        tech = -1001234567890
        business = -1001234567891
    """
    profile_path.write_text(rules)
    config = load_config(profile_path)
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        for index, text in enumerate(
            (
                "Fabrikam announced an operating system.",
                "Fabrikam is advertising a game console and free stickers.",
                "Fabrikam advertising mentions a pricing change.",
            ),
            start=1,
        ):
            save_publication(db, Publication("news", str(index), text, _NOW))
        # With no sources permitted for inference, the pipeline keeps each ambiguous item separate.
        client = ModelClient(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
        assert process_batch(db, config, client, now=_NOW, limit=10).processed == 3

        assert select_stories(db, config, client=None, limit=10) == 3
        first, ad, exception = story_selections(db)
        assert first.primary_topic == "tech"
        assert first.secondary_tags == ("business",)
        assert ad.primary_topic is None and ad.relevance == 0
        assert exception.primary_topic == "tech"
        assert "pricing change" in exception.reason

        profile_path.write_text(
            rules.replace('exceptions = ["pricing change"]', "exceptions = []")
        )
        assert select_stories(db, load_config(profile_path), client=None, limit=10) == 3
        first, ad, exception = story_selections(db)
        assert first.primary_topic == "tech"
        assert ad.relevance == exception.relevance == 0
        assert "advertising" in exception.reason


def test_deferred_semantic_selection_does_not_block_local_selection(tmp_path):
    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.storage import (
        Story,
        pending_publications,
        save_processing_result,
        story_selections,
    )

    class TimeoutEndpoint:
        def open(self, request, *, timeout):
            raise TimeoutError

    model = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=TimeoutEndpoint()
    )
    config = Config(
        sources={"news": {"processing": "local"}},
        topics={"science": {"terms": ["telescope"]}},
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        for number, body in enumerate(
            ("A new observation", "A new telescope"), start=1
        ):
            save_publication(db, Publication("news", str(number), body, _NOW))
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(str(number), body, "", 0, 1),
                contribution="original",
                record_update=True,
            )

        assert select_stories(db, config, client=model, limit=1) == 0
        assert select_stories(db, config, client=model, limit=1) == 1
        (selection,) = story_selections(db)
        assert selection.story_id == "2" and selection.primary_topic == "science"


def test_literal_exclusion_records_reason_even_with_configured_exceptions(tmp_path):
    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.storage import (
        Story,
        pending_publications,
        save_processing_result,
        story_selections,
    )

    class OfflineEndpoint:
        def open(self, request, *, timeout):
            raise TimeoutError

    model = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=OfflineEndpoint()
    )
    config = Config(
        sources={"news": {"processing": "local"}},
        topics={"science": {"terms": ["telescope"]}},
        interests={
            "exclude": ["sponsored announcement", "рекламное объявление"],
            "exceptions": ["price increase", "повышение цены"],
        },
    )
    bodies = [
        "Sponsored announcement: buy a telescope.",
        "Рекламное объявление: купите телескоп.",
    ]
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        for index, body in enumerate(bodies):
            key = str(index)
            save_publication(db, Publication("news", key, body, _NOW))
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(key, body, "", 0, 1),
                contribution="original",
                record_update=True,
            )

        assert select_stories(db, config, client=model, limit=10) == 2
        selections = story_selections(db)
        assert [row.reason for row in selections] == [
            "Excluded by 'sponsored announcement'.",
            "Excluded by 'рекламное объявление'.",
        ]
        assert all(row.primary_topic is None for row in selections)


def test_model_can_resolve_a_paraphrased_exception_to_a_literal_exclusion(tmp_path):
    import io
    import json

    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.storage import (
        Story,
        pending_publications,
        save_processing_result,
        story_selections,
    )

    class ModelEndpoint:
        def open(self, request, *, timeout):
            result = {
                "primary_topic": "science",
                "secondary_tags": [],
                "relevance": 1,
                "reason": "The price increase exception applies.",
            }
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"message": {"content": json.dumps(result)}}]}
                ).encode()
            )

    model = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=ModelEndpoint()
    )
    config = Config(
        sources={"news": {"processing": "local"}},
        topics={"science": {"terms": ["telescope"]}},
        interests={"exclude": ["advertising"], "exceptions": ["price increase"]},
    )
    body = "Advertising: the telescope will cost more next month."
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        save_publication(db, Publication("news", "1", body, _NOW))
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story("1", body, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        assert select_stories(db, config, client=model, limit=10) == 1
        (selection,) = story_selections(db)
        assert selection.primary_topic == "science"
