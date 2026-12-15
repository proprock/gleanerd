from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from gleanerd.config import load_config
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import Source, open_database, save_publication, save_source

_NOW = datetime(2026, 12, 10, 10, tzinfo=UTC)


def test_profile_exception_and_topic_priority_apply_to_future_articles(tmp_path):
    from gleanerd.preferences import select_stories
    from gleanerd.storage import story_selections

    profile_path = tmp_path / "profile.toml"
    rules = """
        [sources.news]
        kind = "rss"
        url = "https://news.example.org/feed.xml"
        processing = "disabled"
        folder = "news"
        [telegram.folders.news]
        title = "News"
        [telegram.folders.news.topics.tech]
        priority = 2
        terms = ["operating system", "pricing change"]
        [telegram.folders.news.topics.business]
        priority = 1
        terms = ["operating system", "pricing change"]
        [interests]
        include = ["operating system"]
        exclude = ["advertising"]
        exceptions = ["pricing change"]
        [telegram.folders.news.topics.tech.telegram]
        channel = -1001234567890
        [telegram.folders.news.topics.business.telegram]
        channel = -1001234567891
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
        assert first.primary_topic == "news.tech"
        assert first.secondary_tags == ("news.business",)
        assert ad.primary_topic is None and ad.relevance == 0
        assert exception.primary_topic == "news.tech"
        assert "pricing change" in exception.reason

        profile_path.write_text(
            rules.replace('exceptions = ["pricing change"]', "exceptions = []")
        )
        changed = load_config(profile_path)
        assert select_stories(db, changed, client=None, limit=10) == 0
        assert story_selections(db) == [first, ad, exception]
        save_publication(
            db,
            Publication(
                "news", "4", "Contoso advertising reports a pricing change.", _NOW
            ),
        )
        assert process_batch(db, changed, client, now=_NOW, limit=10).processed == 1
        assert select_stories(db, changed, client=None, limit=10) == 1
        *saved, latest = story_selections(db)
        assert saved == [first, ad, exception]
        assert latest.primary_topic is None and latest.relevance == 0
        assert "advertising" in latest.reason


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
            assert "exception" in json.loads(request.data)["messages"][0]["content"]
            result = {
                "exception": "price increase",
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


def test_legacy_selections_are_preserved_when_enabling_highlights(tmp_path):
    from dataclasses import replace

    from gleanerd.config import Config
    from gleanerd.model import ModelSelection
    from gleanerd.preferences import select_stories, selection_profile_key
    from gleanerd.storage import story_selections

    class Model(ModelClient):
        calls = 0
        evaluations = 0

        def select(self, source, profile, topics, *, binary=False):
            self.calls += 1
            return ModelSelection("science", (), 1, "Relevant")

        def match_criteria(self, source, criteria):
            self.evaluations += 1
            return (("important",) if "new" in source.text else ()), False

    config = Config(
        sources={"news": {}},
        topics={"science": {"terms": ["telescope"]}},
        criteria={"important": "Big release."},
        source_criteria={"news": {"important": "highlight"}},
    )
    client = Model(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    with closing(open_database(tmp_path / "selection.db")) as db:
        save_source(db, Source("news", "rss", "https://example.org"))
        for i, text in enumerate(("A signal", "A new instrument")):
            save_publication(db, Publication("news", str(i), text, _NOW))
        process_batch(db, config, client, now=_NOW, limit=2)
        assert select_stories(db, config, client=client, limit=2) == 2
        # Simulate decisions written before per-source digests were added.
        db.execute(
            "UPDATE story_selections SET profile_key=?",
            (selection_profile_key(config, client),),
        )
        applied = replace(config, criteria_mode="apply")
        assert select_stories(db, applied, client=client, limit=2) == 0
        changed = replace(applied, interests={"exclude": ["new rule"]})
        assert select_stories(db, changed, client=client, limit=2) == 0
        assert client.evaluations == 0
        assert client.calls == 2
        assert [s.relevance for s in story_selections(db)] == [1, 1]


def test_one_source_rule_change_applies_only_to_new_inputs(tmp_path):
    from dataclasses import replace

    from gleanerd.config import Config
    from gleanerd.model import ModelSelection
    from gleanerd.preferences import select_stories

    calls = []
    criteria_calls = []

    class Model(ModelClient):
        def select(self, source, profile, topics, *, binary=False):
            calls.append(source.text)
            return ModelSelection("science", (), 1, "Relevant")

        def match_criteria(self, source, criteria):
            criteria_calls.append((source.text, criteria))
            return (), False

    config = Config(
        sources={"first": {}, "other": {}},
        topics={"science": {"terms": ["telescope"]}},
        criteria={"one": "Big launch.", "two": "Important changes."},
        source_criteria={"first": {"one": "highlight"}, "other": {"two": "highlight"}},
        criteria_mode="apply",
    )
    client = Model(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    with closing(open_database(tmp_path / "rules.db")) as db:
        for key in config.sources:
            save_source(db, Source(key, "rss", f"https://{key}.example.org"))
            save_publication(db, Publication(key, "1", key, _NOW))
        process_batch(db, config, client, now=_NOW, limit=2)
        assert select_stories(db, config, client=client, limit=2) == 2
        assert sorted(calls) == ["first", "other"]
        calls.clear()
        criteria_calls.clear()
        changed = replace(config, criteria={**config.criteria, "one": "Public launch."})
        assert select_stories(db, changed, client=client, limit=2) == 0
        assert calls == []
        save_publication(db, Publication("first", "2", "Another article", _NOW))
        process_batch(db, changed, client, now=_NOW, limit=2)
        assert select_stories(db, changed, client=client, limit=2) == 1
        assert calls == ["Another article"]
        assert criteria_calls == [("Another article", {"one": "Public launch."})]
        assert select_stories(db, changed, client=client, limit=2) == 0


@pytest.mark.parametrize(
    ("selected", "topic", "outcome"),
    [(True, "science", "accepted"), (False, None, "rejected")],
)
def test_single_topic_retry_uses_boolean_and_preserves_audit(
    tmp_path, selected, topic, outcome
):
    import io
    import json

    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.storage import story_selections

    replies = iter(
        [
            {
                "primary_topic": "foreign",
                "secondary_tags": [],
                "reason": "Bad",
                "relevance": 1,
            },
            {"selected": "false", "reason": "Invalid string"},
            {"selected": selected, "reason": "Decision explanation"},
        ]
    )

    class Endpoint:
        def open(self, request, *, timeout):
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"message": {"content": json.dumps(next(replies))}}]}
                ).encode()
            )

    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=Endpoint()
    )
    config = Config(sources={"news": {}}, topics={"science": {"terms": ["telescope"]}})
    with closing(open_database(tmp_path / "retry.db")) as db:
        save_source(db, Source("news", "rss", "https://example.org"))
        save_publication(db, Publication("news", "1", "Something discovered.", _NOW))
        process_batch(db, config, client, now=_NOW, limit=1)
        assert [
            select_stories(db, config, client=client, limit=1) for _ in range(4)
        ] == [0, 0, 1, 0]
        (selection,) = story_selections(db)
        assert (
            selection.primary_topic,
            selection.secondary_tags,
            selection.reason,
        ) == (topic, (), "Decision explanation")
        assert [
            row["outcome"] for row in db.execute("SELECT outcome FROM decision_log")
        ] == [outcome]


def test_sponsored_route_requires_a_named_exception_even_for_a_valid_topic(tmp_path):
    import io
    import json

    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.storage import story_selections

    fixture = json.loads(
        (Path(__file__).parent / "fixtures/pilot_quality.json").read_text()
    )
    text = next(
        item["text"]
        for item in fixture["publications"]
        if item["id"] == "l10-seaway-highlight"
    )

    class Endpoint:
        def open(self, request, *, timeout):
            result = {
                "primary_topic": "transport",
                "secondary_tags": [],
                "relevance": 1,
                "reason": "Matches the route topic.",
            }
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"message": {"content": json.dumps(result)}}]}
                ).encode()
            )

    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=Endpoint()
    )
    config = Config(
        sources={"news": {"processing": "local"}},
        topics=fixture["topics"],
        interests=fixture["interests"],
    )
    with closing(open_database(tmp_path / "sponsored.db")) as db:
        save_source(db, Source("news", "rss", "https://example.org"))
        save_publication(db, Publication("news", "1", text, _NOW))
        process_batch(db, config, client, now=_NOW, limit=1)
        assert select_stories(db, config, client=client, limit=1) == 1
        (selection,) = story_selections(db)
        assert selection.primary_topic is None
        assert selection.reason == "Excluded by 'рекламное объявление'."


def test_one_enabled_topic_uses_boolean_on_first_attempt(tmp_path):
    import io
    import json

    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.storage import story_selections

    class Endpoint:
        def open(self, request, *, timeout):
            assert (
                "selected (boolean)"
                in json.loads(request.data)["messages"][0]["content"]
            )
            reply = {"selected": True, "reason": "Scientific discovery"}
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"message": {"content": json.dumps(reply)}}]}
                ).encode()
            )

    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=Endpoint()
    )
    config = Config(
        sources={"news": {}},
        topics={"science": {"terms": ["telescope"]}, "other": {"enabled": False}},
    )
    with closing(open_database(tmp_path / "first.db")) as db:
        save_source(db, Source("news", "rss", "https://example.org"))
        save_publication(
            db, Publication("news", "1", "Astronomers discovered a planet.", _NOW)
        )
        process_batch(db, config, client, now=_NOW, limit=1)
        assert select_stories(db, config, client=client, limit=1) == 1
        assert story_selections(db)[0].primary_topic == "science"


@pytest.mark.parametrize(
    ("length", "media", "decision", "expected"),
    [
        (41, True, None, "tech.misc"),
        (256, False, None, "tech.misc"),
        (260, False, None, "tech.misc"),
        (830, None, None, "tech.misc"),
        (260, True, False, None),
        (400, True, True, "tech.it"),
    ],
)
def test_folder_keeps_uncertain_topic_only_for_new_decisions(
    tmp_path, length, media, decision, expected
):
    from gleanerd.preferences import select_stories
    from gleanerd.sources.telegram_folders import (
        apply_folder_sources,
        save_folder_sources,
    )
    from gleanerd.storage import story_selections

    path = tmp_path / "folder.toml"
    path.write_text(
        '[telegram.folders.tech]\ntitle = "IT"\nkeep_uncertain = true\n'
        '[telegram.folders.tech.topics.it]\nterms = ["telescope"]\n'
        "[telegram.folders.tech.topics.it.telegram]\nchannel = -1000000001002\n"
        "[telegram.folders.tech.topics.misc]\nuncertain = true\n"
        "[telegram.folders.tech.topics.misc.telegram]\nchannel = -1000000001003\n"
    )
    base = load_config(path)
    save_folder_sources(base, tmp_path, {"tech": {"news": -1000000001001}})
    config = apply_folder_sources(base, tmp_path)
    assert config.keep_uncertain_sources == {"news"}

    class Client(ModelClient):
        calls = 0

        def _complete(self, stage, instructions, data):
            self.calls += 1
            assert stage == "model_selection"
            assert "null" in instructions
            assert data["publication"]["has_media"] is media
            return {"selected": decision, "reason": "Fixture verdict."}

    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    with closing(open_database(tmp_path / "folder.db")) as db:
        save_source(db, Source("news", "telegram", "fixture"))
        save_publication(
            db, Publication("news", "1", "x" * length, _NOW, has_media=media)
        )
        process_batch(db, config, client, now=_NOW, limit=1)
        assert select_stories(db, config, client=client, limit=1) == 1
        selection = story_selections(db)[0]
        assert selection.primary_topic == expected
        if decision is None:
            assert "uncertain" in selection.reason
        path.write_text(path.read_text().replace("true", "false"))
        changed = apply_folder_sources(load_config(path), tmp_path)
        assert select_stories(db, changed, client=client, limit=1) == 0
        assert client.calls == 1


def test_keep_uncertain_requires_boolean(tmp_path):
    from gleanerd.config import ConfigError

    path = tmp_path / "folder.toml"
    path.write_text('[telegram.folders.tech]\ntitle="IT"\nkeep_uncertain="yes"\n')
    with pytest.raises(ConfigError, match="keep_uncertain"):
        load_config(path)


def test_folder_uncertainty_never_overrides_an_explicit_exclusion(tmp_path):
    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.storage import story_selections

    class Client(ModelClient):
        def _complete(self, stage, instructions, data):
            raise AssertionError("A local exclusion needs no model")

    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    config = Config(
        sources={"news": {"processing": "local"}},
        keep_uncertain_sources=frozenset({"news"}),
        topics={"tech": {"terms": ["software"]}},
        interests={"exclude": ["advertisement"]},
    )
    with closing(open_database(tmp_path / "folder.db")) as db:
        save_source(db, Source("news", "telegram", "fixture"))
        save_publication(
            db,
            Publication("news", "1", "Advertisement. Buy now!", _NOW, has_media=True),
        )
        process_batch(db, config, client, now=_NOW, limit=1)
        assert select_stories(db, config, client=client, limit=1) == 1
        assert story_selections(db)[0].primary_topic is None


@pytest.mark.parametrize(
    "reply", [{"reason": "Unknown"}, {"selected": "null", "reason": "Unknown"}]
)
def test_folder_requires_an_explicit_null_for_uncertainty(reply):
    from gleanerd.model import FolderSelectionSource, ModelResponseError

    class Client(ModelClient):
        def _complete(self, stage, instructions, data):
            return reply

    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    with pytest.raises(ModelResponseError):
        client.check_folder(FolderSelectionSource(1, "Caption.", "local", True), {})


def test_folder_keeps_only_the_uncertain_survivor_after_criteria(tmp_path):
    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.storage import story_selections

    class Client(ModelClient):
        selections = 0

        def _complete(self, stage, instructions, data):
            if stage == "model_criteria":
                matched = ["ad"] if data["publication"]["text"] == "Buy now!" else []
                return {"matched": matched, "uncertain": False}
            assert stage == "model_selection"
            assert data["publication"]["text"] == "Вот это поворот!"
            self.selections += 1
            return {"selected": None, "reason": "Missing context."}

    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    config = Config(
        sources={"news": {"processing": "local"}},
        keep_uncertain_sources=frozenset({"news"}),
        topics={"tech": {"terms": ["software"]}, "misc": {"uncertain": True}},
        criteria_mode="apply",
        criteria={"ad": "A sales pitch."},
        source_criteria={"news": {"ad": "ignore"}},
    )
    with closing(open_database(tmp_path / "folder.db")) as db:
        save_source(db, Source("news", "telegram", "fixture"))
        for i, text in enumerate(["Buy now!", "Вот это поворот!", "Вот это поворот!"]):
            save_publication(
                db, Publication("news", str(i), text, _NOW, has_media=True)
            )
        process_batch(db, config, client, now=_NOW, limit=3)
        assert select_stories(db, config, client=client, limit=3) == 1
        assert client.selections == 1
        (selection,) = story_selections(db)
        assert selection.primary_topic == "misc"


@pytest.mark.parametrize(("verdict", "expected"), [(None, "misc"), (False, None)])
def test_folder_post_without_a_topic_among_several_goes_to_uncertain(
    tmp_path, verdict, expected
):
    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.storage import story_selections

    stages = []

    class Client(ModelClient):
        def _complete(self, stage, instructions, data):
            assert stage == "model_selection"
            if "has_media" not in data["publication"]:
                stages.append("topics")
                assert [t["key"] for t in data["profile"]["topics"]] == [
                    "politics",
                    "tech",
                ]
                return {
                    "primary_topic": None,
                    "secondary_tags": [],
                    "relevance": 0,
                    "reason": "No topic fits.",
                }
            stages.append("folder")
            return {"selected": verdict, "reason": "Fixture verdict."}

    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    config = Config(
        sources={"news": {"processing": "local"}},
        keep_uncertain_sources=frozenset({"news"}),
        topics={
            "tech": {"terms": ["software"]},
            "politics": {"terms": ["elections"]},
            "misc": {"title": "Misc", "uncertain": True},
        },
    )
    with closing(open_database(tmp_path / "folder.db")) as db:
        save_source(db, Source("news", "telegram", "fixture"))
        save_publication(db, Publication("news", "1", "Вот это поворот!", _NOW))
        process_batch(db, config, client, now=_NOW, limit=1)
        assert select_stories(db, config, client=client, limit=1) == 1
        assert stages == ["topics", "folder"]
        assert story_selections(db)[0].primary_topic == expected


def test_without_an_uncertain_topic_an_undecided_folder_post_is_rejected(tmp_path):
    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.storage import story_selections

    class Client(ModelClient):
        def _complete(self, stage, instructions, data):
            assert "has_media" not in data["publication"], "no folder check"
            return {
                "primary_topic": None,
                "secondary_tags": [],
                "relevance": 0,
                "reason": "No topic fits.",
            }

    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    config = Config(
        sources={"news": {"processing": "local"}},
        keep_uncertain_sources=frozenset({"news"}),
        topics={"tech": {"terms": ["software"]}, "politics": {"terms": ["elections"]}},
    )
    with closing(open_database(tmp_path / "folder.db")) as db:
        save_source(db, Source("news", "telegram", "fixture"))
        save_publication(db, Publication("news", "1", "Вот это поворот!", _NOW))
        process_batch(db, config, client, now=_NOW, limit=1)
        assert select_stories(db, config, client=client, limit=1) == 1
        assert story_selections(db)[0].primary_topic is None


def test_each_story_is_routed_among_its_first_posts_folder_topics(tmp_path):
    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.storage import story_selections

    config = Config(
        sources={
            "it_feed": {"processing": "disabled", "folder": "it"},
            "pol_feed": {"processing": "disabled", "folder": "politics"},
        },
        topics={
            "it_space": {"terms": ["telescope"]},
            "pol_space": {"terms": ["telescope"]},
        },
        topic_folders={"it_space": "it", "pol_space": "politics"},
    )
    with closing(open_database(tmp_path / "folders.db")) as db:
        for source, text in (
            ("it_feed", "A new telescope sees far."),
            ("pol_feed", "Parliament funds a telescope."),
        ):
            save_source(db, Source(source, "rss", f"https://{source}.test/"))
            save_publication(db, Publication(source, "1", text, _NOW))
        client = ModelClient(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
        process_batch(db, config, client, now=_NOW, limit=2)
        assert select_stories(db, config, client=None, limit=2) == 2
        assert {s.primary_topic for s in story_selections(db)} == {
            "it_space",
            "pol_space",
        }


def test_source_without_topics_in_its_folder_is_rejected(tmp_path):
    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.storage import story_selections

    config = Config(
        sources={"pol_feed": {"processing": "disabled", "folder": "politics"}},
        topics={"it_space": {"terms": ["telescope"]}},
        topic_folders={"it_space": "it"},
    )
    with closing(open_database(tmp_path / "folders.db")) as db:
        save_source(db, Source("pol_feed", "rss", "https://pol.test/"))
        save_publication(db, Publication("pol_feed", "1", "A telescope.", _NOW))
        client = ModelClient(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
        process_batch(db, config, client, now=_NOW, limit=1)
        assert select_stories(db, config, client=None, limit=1) == 1
        assert story_selections(db)[0].primary_topic is None
