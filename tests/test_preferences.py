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


def test_without_a_permitted_model_a_keyword_routes_and_exceptions_apply(tmp_path):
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
        keywords = ["operating system", "pricing change"]
        [telegram.folders.news.topics.business]
        keywords = ["quarterly results"]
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
        assert ad.primary_topic is None and ad.relevance == 0
        assert exception.primary_topic == "news.tech"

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


def test_a_failed_topic_choice_defers_until_a_later_cycle(tmp_path):
    from dataclasses import replace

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
        topics={"science": {"keywords": ["telescope"]}},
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

        assert select_stories(db, config, client=model, limit=2) == 0
        assert story_selections(db) == []
        offline = replace(config, sources={"news": {"processing": "disabled"}})
        assert select_stories(db, offline, client=model, limit=2) == 2
        assert [s.primary_topic for s in story_selections(db)] == [None, "science"]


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
        topics={"science": {"keywords": ["telescope"]}},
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
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            if "topics" in data:
                result = {"topic": "science", "reason": "Astronomy."}
            else:
                assert data["profile"] == {"exceptions": ["price increase"]}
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
        topics={"science": {"keywords": ["telescope"]}},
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
    from gleanerd.preferences import select_stories, selection_profile_key
    from gleanerd.storage import story_selections

    class Model(ModelClient):
        calls = 0
        evaluations = 0

        def choose_topic(self, source, topics):
            self.calls += 1
            return "science", "Relevant"

        def match_criteria(self, source, criteria):
            self.evaluations += 1
            return (("important",) if "new" in source.text else ()), False

    config = Config(
        sources={"news": {}},
        topics={"science": {"keywords": ["telescope"]}},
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
    from gleanerd.preferences import select_stories

    calls = []
    criteria_calls = []

    class Model(ModelClient):
        def choose_topic(self, source, topics):
            calls.append(source.text)
            return "science", "Relevant"

        def match_criteria(self, source, criteria):
            criteria_calls.append((source.text, criteria))
            return (), False

    config = Config(
        sources={"first": {}, "other": {}},
        topics={"science": {"keywords": ["telescope"]}},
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
            result = {"topic": "transport", "reason": "Matches the route topic."}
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
        def _complete(self, stage, instructions, data, **kwargs):
            raise AssertionError("A local exclusion needs no model")

    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    config = Config(
        sources={"news": {"processing": "local"}},
        keep_uncertain_sources=frozenset({"news"}),
        topics={"tech": {"keywords": ["software"]}},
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
            "it_space": {"keywords": ["telescope"]},
            "pol_space": {"keywords": ["telescope"]},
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
        topics={"it_space": {"keywords": ["telescope"]}},
        topic_folders={"it_space": "it"},
    )
    with closing(open_database(tmp_path / "folders.db")) as db:
        save_source(db, Source("pol_feed", "rss", "https://pol.test/"))
        save_publication(db, Publication("pol_feed", "1", "A telescope.", _NOW))
        client = ModelClient(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
        process_batch(db, config, client, now=_NOW, limit=1)
        assert select_stories(db, config, client=None, limit=1) == 1
        assert story_selections(db)[0].primary_topic is None


_VECTORS = {
    "Games: video games and studios": [1.0, 0.0, 0.0],
    "Science: research and space": [0.0, 1.0, 0.0],
    "Nature: animals and weather": [0.0, 0.0, 1.0],
    "Security: vulnerabilities": [0.6, 0.0, 0.8],
}


class _EmbeddingModel(ModelClient):
    """Embeds texts from a fixed table and records topic choices."""

    def __init__(self, story_vectors, choice=None):
        super().__init__(
            ModelSettings("http://127.0.0.1:8080/v1", "chat", embedding="embed")
        )
        self.story_vectors = story_vectors
        self.choice = choice
        self.offered = []

    def embed(self, texts):
        prefix = "task: classification | query: "
        assert all(text.startswith(prefix) for text in texts)
        texts = [text.removeprefix(prefix) for text in texts]
        return [_VECTORS.get(text) or self.story_vectors[text] for text in texts]

    def choose_topic(self, source, topics):
        self.offered.append(tuple(topics))
        if isinstance(self.choice, Exception):
            raise self.choice
        return self.choice, "Fixture choice."


def _folder_config(*, keep_uncertain=False, **processing):
    from gleanerd.config import Config, TopicChoice

    topics = {
        "news.games": {"title": "Games", "description": "video games and studios"},
        "news.science": {
            "title": "Science",
            "description": "research and space",
            "keywords": ["telescope"],
        },
        "news.nature": {"title": "Nature", "description": "animals and weather"},
        "news.security": {"title": "Security", "description": "vulnerabilities"},
        "news.misc": {"title": "Misc", "uncertain": True},
    }
    return Config(
        sources={"news": {"processing": "local", "folder": "news"}},
        topics=topics,
        topic_folders=dict.fromkeys(topics, "news"),
        keep_uncertain_sources=frozenset({"news"} if keep_uncertain else ()),
        topic_choice=TopicChoice(**processing),
    )


def _select_one(tmp_path, config, client, text):
    from gleanerd.preferences import select_stories
    from gleanerd.storage import (
        Story,
        pending_publications,
        save_processing_result,
        story_selections,
    )

    tmp_path.mkdir(exist_ok=True)
    with closing(open_database(tmp_path / "choice.db")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed"))
        save_publication(db, Publication("news", "1", text, _NOW))
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story("1", text, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        saved = select_stories(db, config, client=client, limit=1)
        return saved, story_selections(db)


def test_a_clear_embedding_lead_decides_without_the_chat_model(tmp_path):
    text = "Valve announced a new Half-Life."
    client = _EmbeddingModel({text: [0.9, 0.1, 0.0]})

    saved, (selection,) = _select_one(tmp_path, _folder_config(), client, text)

    assert saved == 1
    assert selection.primary_topic == "news.games"
    assert client.offered == []


def test_a_close_call_offers_the_three_closest_topics_to_the_model(tmp_path):
    text = "Snow leopards climbed into a sheep pen."
    client = _EmbeddingModel({text: [0.1, 0.5, 0.5]}, choice="news.nature")

    _, (selection,) = _select_one(tmp_path, _folder_config(), client, text)

    assert selection.primary_topic == "news.nature"
    (offered,) = client.offered
    assert sorted(offered) == ["news.nature", "news.science", "news.security"]


def test_keyword_weight_can_turn_a_close_call_into_a_decision(tmp_path):
    text = "A telescope spotted a migrating flock."
    vectors = {text: [0.0, 0.5, 0.5]}
    close = _EmbeddingModel(vectors, choice="news.nature")
    weighted = _EmbeddingModel(vectors, choice="news.nature")

    _, (tied,) = _select_one(
        tmp_path / "a", _folder_config(keyword_weight=0.0), close, text
    )
    _, (boosted,) = _select_one(
        tmp_path / "b", _folder_config(keyword_weight=0.2), weighted, text
    )

    assert tied.primary_topic == "news.nature" and close.offered
    assert boosted.primary_topic == "news.science" and weighted.offered == []


@pytest.mark.parametrize(
    ("keep_uncertain", "expected"), [(True, "news.misc"), (False, None)]
)
def test_when_no_topic_fits_only_keep_uncertain_folders_keep_the_post(
    tmp_path, keep_uncertain, expected
):
    text = "Вот это поворот!"
    client = _EmbeddingModel({text: [0.0, 1.0, 1.0]}, choice=None)

    _, (selection,) = _select_one(
        tmp_path, _folder_config(keep_uncertain=keep_uncertain), client, text
    )

    assert selection.primary_topic == expected
    assert "Fixture choice." in selection.reason


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Итоги дня: главное за день.", "mirror.all"),
        ("Обычная новость канала.", None),
    ],
)
def test_a_fixed_folder_routes_without_a_model_and_honours_require(
    tmp_path, text, expected
):
    from gleanerd.config import TelegramFolder
    from gleanerd.preferences import select_stories
    from gleanerd.storage import (
        Story,
        pending_publications,
        save_processing_result,
        story_selections,
    )

    class Client(ModelClient):
        def _complete(self, stage, instructions, data, **kwargs):
            raise AssertionError("A fixed folder needs no topic choice")

    from gleanerd.config import Config

    config = Config(
        sources={"mirror": {"processing": "local", "folder": "mirror"}},
        topics={"mirror.all": {"title": "Сводка", "fixed": True}},
        topic_folders={"mirror.all": "mirror"},
        telegram_folders={
            "mirror": TelegramFolder(
                "Сводка", "local", fixed=True, require=("итоги дня",)
            )
        },
    )
    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    with closing(open_database(tmp_path / "fixed.db")) as db:
        save_source(db, Source("mirror", "telegram", "1"))
        save_publication(db, Publication("mirror", "1", text, _NOW))
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story("1", text, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        assert select_stories(db, config, client=client, limit=1) == 1
        (selection,) = story_selections(db)
    assert selection.primary_topic == expected
    if expected is None:
        assert "required marker" in selection.reason


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Итоги дня: главное за день.", "politics.politics"),
        ("Обычная новость канала.", None),
    ],
)
def test_a_source_route_overrides_topic_choice_in_its_folder(tmp_path, text, expected):
    from gleanerd.config import Config, TelegramFolder

    class Client(ModelClient):
        def _complete(self, stage, instructions, data, **kwargs):
            raise AssertionError("A source route needs no topic choice")

    config = Config(
        sources={
            "mirror": {
                "processing": "local",
                "folder": "politics",
                "topic": "politics",
                "require": ["итоги дня"],
            }
        },
        topics={
            "politics.politics": {"title": "Политика"},
            "politics.front": {"title": "Фронт"},
        },
        topic_folders={"politics.politics": "politics", "politics.front": "politics"},
        telegram_folders={"politics": TelegramFolder("Politics", "local")},
    )
    from gleanerd.preferences import select_stories
    from gleanerd.storage import (
        Story,
        pending_publications,
        save_processing_result,
        story_selections,
    )

    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    with closing(open_database(tmp_path / "route.db")) as db:
        save_source(db, Source("mirror", "telegram", "1"))
        save_publication(db, Publication("mirror", "1", text, _NOW))
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story("1", text, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        assert select_stories(db, config, client=client, limit=1) == 1
        (selection,) = story_selections(db)
    assert selection.primary_topic == expected


def test_a_sources_repeated_footer_is_left_out_of_topic_choice(tmp_path):
    from gleanerd.preferences import select_stories
    from gleanerd.storage import (
        Story,
        pending_publications,
        save_processing_result,
        story_selections,
    )

    footer = "Subscribe | Our site https://example.org"
    news = "A telescope found a new comet."
    client = _EmbeddingModel({news: [0.0, 1.0, 0.0]})
    with closing(open_database(tmp_path / "footer.db")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed"))
        for number in (1, 2):
            save_publication(
                db,
                Publication("news", str(number), f"Old post {number}\n{footer}", _NOW),
            )
        save_publication(db, Publication("news", "3", f"{news}\n{footer}", _NOW))
        item = next(
            p
            for p in pending_publications(db, limit=5)
            if p.publication.native_id == "3"
        )
        assert save_processing_result(
            db,
            item,
            Story("3", news, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        # The fixture embeds only the news line; the footer would be unknown.
        assert select_stories(db, _folder_config(), client=client, limit=1) == 1
        (selection,) = story_selections(db)
    assert selection.primary_topic == "news.science"


def test_a_line_seen_twice_is_not_a_signature(tmp_path):
    from gleanerd.preferences import _Signatures

    with closing(open_database(tmp_path / "lines.db")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed"))
        save_publication(db, Publication("news", "1", "Shared line\nOne", _NOW))
        save_publication(db, Publication("news", "2", "Shared line\nTwo", _NOW))
        signatures = _Signatures(db)
        assert signatures.strip("news", "Shared line\nTwo") == "Shared line\nTwo"
        save_publication(db, Publication("news", "3", "Shared line\nThree", _NOW))
        assert _Signatures(db).strip("news", "Shared line\nThree") == "Three"
        # A post made only of signature lines keeps its text.
        assert _Signatures(db).strip("news", "Shared line") == "Shared line"


def test_a_topic_example_decides_a_story_its_description_left_close():
    from gleanerd.config import TopicChoice
    from gleanerd.preferences import TopicRule, _TopicRanker

    text = "Snow leopards climbed into a sheep pen."
    client = _EmbeddingModel({text: [0.0, 0.7, 0.7]})
    topics = (
        TopicRule("news.science", "Science: research and space", ()),
        TopicRule("news.nature", "Nature: animals and weather", ()),
    )
    plain = _TopicRanker(client, TopicChoice(0.03, 0.03))
    assert abs(plain.rank(text, topics)[0][0] - plain.rank(text, topics)[1][0]) < 1e-9

    examples = {"news.nature": [[0.0, 0.6, 0.8]]}
    ranked = _TopicRanker(client, TopicChoice(0.03, 0.03), examples).rank(text, topics)
    assert ranked[0][1].key == "news.nature"
    assert ranked[0][0] - ranked[1][0] > 0.03


def _liked_story(db, destination, reaction, *, topic="news.nature", name="s1"):
    from gleanerd.storage import Story, pending_publications, save_processing_result

    save_publication(db, Publication("news", name, f"Text of {name}", _NOW))
    item = next(
        p for p in pending_publications(db, limit=10) if p.publication.native_id == name
    )
    save_processing_result(
        db,
        item,
        Story(name, f"Text of {name}", topic, 1, 1),
        contribution="original",
        record_update=True,
    )
    db.execute("UPDATE stories SET topic = ? WHERE id = ?", (topic, name))
    message = abs(hash(name)) % 10_000 + 1
    db.execute(
        """INSERT INTO telegram_reaction_targets
        (destination, message_id, story_id, number, is_test) VALUES (?, ?, ?, 1, 0)""",
        (str(destination), message, name),
    )
    db.execute(
        """INSERT INTO telegram_reaction_observations
        (destination, message_id, observed_at, reaction) VALUES (?, ?, 'now', ?)""",
        (str(destination), message, reaction),
    )
    return message


def test_a_thumbs_up_in_the_topic_channel_becomes_its_example(tmp_path):
    from gleanerd.storage import refresh_reaction_examples, topic_example_vectors

    channels = {"news.nature": -100, "news.science": -200}
    with closing(open_database(tmp_path / "examples.db")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed"))
        liked = _liked_story(db, -100, "👍", name="liked")
        _liked_story(db, -100, "👎", name="disliked")
        _liked_story(db, -200, "👍", name="elsewhere")
        refresh_reaction_examples(db, channels)
        calls = []

        def embed(texts):
            calls.append(list(texts))
            return [[1.0, 0.0] for _ in texts]

        assert topic_example_vectors(db, channels, "embed", embed) == {
            "news.nature": [[1.0, 0.0]]
        }
        assert calls == [["Text of liked"]]
        assert topic_example_vectors(db, channels, "embed", embed) == {
            "news.nature": [[1.0, 0.0]]
        }
        assert len(calls) == 1

        db.execute(
            """INSERT INTO telegram_reaction_observations
            (destination, message_id, observed_at, reaction)
            VALUES ('-100', ?, 'later', NULL)""",
            (liked,),
        )
        refresh_reaction_examples(db, channels)
        assert topic_example_vectors(db, channels, "embed", embed) == {}
