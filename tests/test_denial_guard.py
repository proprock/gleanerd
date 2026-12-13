from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.config import Config
from gleanerd.model import ModelClient, ModelDecision, ModelSettings
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    eligible_story_updates,
    open_database,
    save_publication,
    save_source,
    story_publications,
)

_NOW = datetime(2026, 12, 12, tzinfo=UTC)
_CLAIM = "The AX-221 project received approval."


def _replay(tmp_path, original, followup, label="repeat"):
    class Model(ModelClient):
        calls = 0

        def compare(self, incoming, candidates, **kwargs):
            self.calls += 1
            ((key, support),) = candidates.items()
            return ModelDecision(label, key, (incoming.id, support.id))

    model = Model(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    config = Config(sources={"news": {}, "agency": {}})
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        for source, text in (("news", original), ("agency", followup)):
            save_source(db, Source(source, "rss", f"https://{source}.example.org"))
            save_publication(db, Publication(source, "1", text, _NOW))
            assert process_batch(db, config, model, now=_NOW, limit=1).processed == 1
        assert model.calls == 1
        updates = eligible_story_updates(db)
        links = list(story_publications(db, updates[0].story_id))
        return updates, links


@pytest.mark.parametrize(
    ("claim", "denial"),
    [
        (_CLAIM, "The regulator denies the following claim. " + _CLAIM),
        (
            "Проект AX-221 получил одобрение.",
            "Регулятор опроверг сообщение об одобрении проекта AX-221.",
        ),
    ],
    ids=["english", "russian"],
)
def test_denial_mislabeled_as_repeat_remains_independently_eligible(
    tmp_path, claim, denial
):
    (original, followup), links = _replay(tmp_path, claim, denial)
    assert followup.story_id != original.story_id
    assert followup.contribution == "denial_conflict"
    assert followup.excerpt == denial
    assert followup.source_id == "agency"
    assert len(links) == 1


def test_routine_attribution_still_attaches_as_repeat(tmp_path):
    (original,), links = _replay(
        tmp_path, _CLAIM, "The regulator reports the following. " + _CLAIM
    )
    assert original.excerpt == _CLAIM
    assert {item.publication.source_id: role for item, role in links} == {
        "news": "original",
        "agency": "repeat",
    }


def test_denial_classified_as_correction_stays_in_original_story(tmp_path):
    denial = "The regulator denies the following claim. " + _CLAIM
    (original, followup), _ = _replay(tmp_path, _CLAIM, denial, "correction")
    assert followup.story_id == original.story_id
    assert followup.number == 2
    assert followup.contribution == "correction"


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("district 101", "district 103"),
        ("industrial park 1", "district 101"),
        ("Warsaw", "Krakow"),
        ("district 101", "district 101 and district 102"),
    ],
)
def test_location_conflict_is_not_a_repeat(tmp_path, left, right):
    (old, new), _ = _replay(
        tmp_path,
        f"AX-221 opened a laboratory in {left}.",
        f"AX-221 opened another laboratory in {right}.",
    )
    assert old.story_id != new.story_id
    assert new.contribution == "location_conflict"


def test_same_district_retelling_keeps_both_links(tmp_path):
    (old,), links = _replay(
        tmp_path,
        "AX-221 opened a laboratory in district 103.",
        "Открыта лаборатория AX-221 в районе №103.",
    )
    assert len(links) == 2
    assert old.number == 1


def test_location_correction_stays_with_original(tmp_path):
    (old, new), _ = _replay(
        tmp_path,
        "AX-221 opened a laboratory in district 101.",
        "Correction. AX-221 opened in district 103.",
        "correction",
    )
    assert old.story_id == new.story_id
    assert new.contribution == "correction"


@pytest.mark.parametrize(
    ("first", "second", "reason"),
    [
        (
            "Software update for Argo Vale 5 opens new features.",
            "Software update for Argo Vale 9 opens new features.",
            "product_conflict",
        ),
        (
            "AX-221 added twelve stations.",
            "AX-221 added another two stations.",
            "additional_quantity",
        ),
        (
            "В районе 3 заработала сеть датчиков AX-221.",
            "Сеть AX-221 расширена. Подключены ещё две станции.",
            "additional_quantity",
        ),
    ],
)
def test_model_repeat_cannot_hide_new_numbered_product_or_expansion(
    tmp_path, first, second, reason
):
    (old, new), _ = _replay(tmp_path, first, second)
    assert new.story_id != old.story_id
    assert new.contribution == reason


@pytest.mark.parametrize(
    ("collection", "episode"),
    [
        (
            "Собрали все серии сериала Маяк: архитектура системы.",
            "В первой серии сериала Маяк разбираем архитектуру системы.",
        ),
        (
            "Все выпуски сериала Маяк об архитектуре системы доступны.",
            "В заключительном выпуске сериала Маяк разбираем архитектуру системы.",
        ),
        (
            "All episodes of Beacon series explore system architecture.",
            "The first episode of Beacon series explores system architecture.",
        ),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_collection_and_individual_episode_do_not_become_repeat(
    tmp_path, collection, episode, reverse
):
    first, second = (episode, collection) if reverse else (collection, episode)
    (old, new), _ = _replay(tmp_path, first, second)
    assert old.story_id != new.story_id
    assert new.contribution == "series_conflict"


def test_collection_and_episode_can_be_explicit_model_update(tmp_path):
    collection = "Собрали все серии сериала Маяк: архитектура системы."
    episode = "В первой серии сериала Маяк разбираем архитектуру системы."
    (old, new), _ = _replay(tmp_path, collection, episode, "update")
    assert old.story_id == new.story_id
    assert new.contribution == "update"


def test_episode_repeat_is_not_split_by_series_guard(tmp_path):
    (old,), links = _replay(
        tmp_path,
        "Первая серия сериала Маяк: архитектура системы.",
        "Первая серия сериала Маяк подробно раскрывает архитектуру системы.",
    )
    assert old.number == 1
    assert len(links) == 2


def test_ambiguous_collection_that_also_names_an_episode_is_not_split(tmp_path):
    (old,), links = _replay(
        tmp_path,
        "Все серии сериала Маяк, включая первую серию об архитектуре системы.",
        "Первая серия сериала Маяк подробно раскрывает архитектуру системы.",
    )
    assert old.number == 1
    assert len(links) == 2


def test_translated_expansion_still_matches_as_repeat(tmp_path):
    (_story,), links = _replay(
        tmp_path,
        "AX-221 added another two stations.",
        "К AX-221 подключены ещё две станции.",
    )
    assert len(links) == 2


@pytest.mark.parametrize(
    ("extra", "district", "linked"),
    [
        ("", 4, True),
        ("", 7, False),
        ("A separate AX-221 grant in district 4.", 4, False),
    ],
)
def test_only_unique_shown_expansion_in_same_district_keeps_both_links(
    tmp_path, extra, district, linked
):
    from gleanerd.digest import build_digest_entries
    from gleanerd.preferences import select_stories
    from gleanerd.storage import (
        Story,
        mark_story_update_shown,
        pending_publications,
        save_processing_result,
    )

    class Client(ModelClient):
        def compare(self, incoming, candidates, **kwargs):
            return ModelDecision(
                "repeat", "initial", (incoming.id, candidates["initial"].id)
            )

    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fake"))
    config = Config(sources={"news": {}}, topics={"tech": {"terms": ["stations"]}})
    initial = "AX-221 opened 18 stations in district 4."
    update = f"AX-221 in district {district} added another two stations."
    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("news", "rss", "https://example.org"))
        for key, text in [("initial", initial), ("other", extra), ("new", update)]:
            if not text:
                continue
            save_publication(
                db,
                Publication(
                    "news", key, text, _NOW, original_url=f"https://example.org/{key}"
                ),
            )
            if key != "new":
                (item,) = pending_publications(db, limit=1)
                assert save_processing_result(
                    db,
                    item,
                    Story(key, text, "", 0, 1),
                    contribution="original",
                    record_update=True,
                )
                mark_story_update_shown(db, key, 1, shown_at=_NOW)
        assert process_batch(db, config, client, now=_NOW, limit=1).processed == 1
        select_stories(db, config, client=None, limit=10)
        (entry,) = build_digest_entries(db, config, client=None)
        assert entry.description == update
        assert entry.contribution == ("update" if linked else "additional_quantity")
        assert [x.url for x in entry.source_links] == ["https://example.org/new"] + (
            ["https://example.org/initial"] if linked else []
        )
