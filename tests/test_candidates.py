from contextlib import closing
from datetime import UTC, datetime, timedelta

from gleanerd.config import load_config
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
)

_NOW = datetime(2026, 12, 10, 10, tzinfo=UTC)


def _stored_story(db, key, text, *, fetched_at=None, url=None):
    save_publication(
        db, Publication("source", key, text, fetched_at or _NOW, original_url=url)
    )
    (pending,) = pending_publications(db, limit=1)
    story = Story(key, text, "technology", 1.0, 1)
    assert save_processing_result(db, pending, story, contribution="original")
    return story


def test_release_id_shortlists_related_story_while_company_only_stays_separate(
    tmp_path,
):
    from gleanerd.processing.candidates import find_candidates

    config_file = tmp_path / "config.toml"
    config_file.write_text("[processing]\nlookback_hours = 48\ncandidate_limit = 3\n")
    config = load_config(config_file)

    with closing(open_database(tmp_path / "stories.sqlite3")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        _stored_story(db, "release", "Acme выпустила обновление ACME-314 для сервера.")
        _stored_story(db, "unrelated", "Acme opened a new office in Warsaw.")
        _stored_story(
            db,
            "outside-window",
            "Acme previously postponed ACME-314.",
            fetched_at=_NOW - timedelta(days=3),
        )
        incoming = Publication(
            "source", "new", "Acme calls ACME-314 a stability release.", _NOW
        )

        matches = find_candidates(db, incoming, now=_NOW, settings=config.comparison)

    assert [match.story.id for match in matches] == ["release"]
    evidence = matches[0].evidence
    assert evidence.identifiers == ("acme-314",)
    assert "acme" in evidence.names


def test_candidate_limit_and_link_evidence_are_reported_without_attaching_item(
    tmp_path,
):
    from gleanerd.processing.candidates import find_candidates

    config_file = tmp_path / "config.toml"
    config_file.write_text("[processing]\ncandidate_limit = 1\n")
    config = load_config(config_file)
    url = "https://news.example.org/launch?episode=1"

    with closing(open_database(tmp_path / "stories.sqlite3")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        _stored_story(
            db, "figures-one", "The Observatory reported 25 launches.", url=url
        )
        _stored_story(
            db, "figures-two", "The Observatory reported 52 launches.", url=url
        )
        incoming = Publication(
            "source",
            "new",
            "The Observatory reported 57 launches.",
            _NOW,
            original_url=url,
        )
        save_publication(db, incoming)

        matches = find_candidates(db, incoming, now=_NOW, settings=config.comparison)

        assert len(matches) == 1
        assert matches[0].evidence.links == (url,)
        assert [item.publication for item in pending_publications(db, limit=10)] == [
            incoming
        ]


def test_normalized_dates_and_names_are_visible_in_match_evidence(tmp_path):
    from gleanerd.config import ComparisonSettings
    from gleanerd.processing.candidates import find_candidates

    with closing(open_database(tmp_path / "stories.sqlite3")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        _stored_story(db, "sky", "Acme reported on 10.12.2026.")
        incoming = Publication("source", "new", "Acme выступила 2026-12-10.", _NOW)

        (match,) = find_candidates(
            db, incoming, now=_NOW, settings=ComparisonSettings()
        )

    assert match.evidence.names == ("acme",)
    assert match.evidence.dates == ("2026-12-10",)


def test_forward_commentary_matches_public_origin_by_native_channel_id(tmp_path):
    from gleanerd.config import ComparisonSettings
    from gleanerd.processing.candidates import find_candidates

    with closing(open_database(tmp_path / "stories.sqlite3")) as db:
        save_source(db, Source("source", "telegram", "1234"))
        _stored_story(
            db,
            "5",
            "The telescope found a new galaxy.",
            url="https://t.me/observatory/5",
        )
        incoming = Publication(
            "other", "1", "I disagree.", _NOW, forward_reference="https://t.me/c/1234/5"
        )
        (match,) = find_candidates(
            db, incoming, now=_NOW, settings=ComparisonSettings()
        )

    assert match.story.id == "5"
    assert match.evidence.links == ("https://t.me/c/1234/5",)
    assert (
        match.supporting_publication.publication.original_url
        == "https://t.me/observatory/5"
    )


def test_named_notice_requires_more_evidence_than_shared_words(tmp_path):
    from gleanerd.config import ComparisonSettings
    from gleanerd.processing.candidates import find_candidates

    original = "Lumenvale opened an engineering lab at North Quay."
    pricing = "Lumenvale announced higher subscription prices for North Quay in PR-671."
    url = "https://news.example.org/pricing"
    with closing(open_database(tmp_path / "stories.sqlite3")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        _stored_story(db, "lab", original)
        _stored_story(db, "prices", "Lumenvale published its price notice PR-671.")
        _stored_story(
            db, "direct-link", "The publisher announced a price increase.", url=url
        )
        incoming = Publication("source", "new", pricing, _NOW, original_url=url)
        matches = find_candidates(db, incoming, now=_NOW, settings=ComparisonSettings())

    assert {match.story.id for match in matches} == {"direct-link", "prices"}


def test_new_identifier_keeps_candidate_with_shared_event_details(tmp_path):
    from gleanerd.config import ComparisonSettings
    from gleanerd.processing.candidates import find_candidates

    original = (
        "Acme Atlas database release adds online backups and encrypted snapshots."
    )
    correction = f"{original} The vendor confirmed version v2.4.0."
    with closing(open_database(tmp_path / "stories.sqlite3")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        _stored_story(db, "release", original)
        incoming = Publication("source", "new", correction, _NOW)
        matches = find_candidates(db, incoming, now=_NOW, settings=ComparisonSettings())

    assert [match.story.id for match in matches] == ["release"]


def test_distinct_notice_ids_do_not_match_through_an_unnumbered_retelling(tmp_path):
    from gleanerd.config import ComparisonSettings
    from gleanerd.processing.candidates import find_candidates

    original = "Brookmere announced release JT-410 for Juniper Track on 2026-11-18."
    retelling = "Brookmere's Juniper Track software update helps trail crews export routes offline."
    different = (
        "Brookmere announced software update JR-530 for Juniper Radio on 2026-11-18. "
        "It lets trail crews relay messages between radios."
    )
    now = _NOW
    with closing(open_database(tmp_path / "stories.sqlite3")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        story = _stored_story(db, "track", original)
        save_publication(db, Publication("source", "retelling", retelling, now))
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(db, item, story, contribution="repeat")
        incoming = Publication("source", "radio", different, now)

        assert (
            find_candidates(db, incoming, now=now, settings=ComparisonSettings()) == []
        )


def test_generic_shared_wording_does_not_override_distinct_notice_ids(tmp_path):
    from gleanerd.config import ComparisonSettings
    from gleanerd.processing.candidates import find_candidates

    original = (
        "Lumenvale released orbit recorder update ORB-214. "
        "The software update makes offline playback available on 12 models."
    )
    different = (
        "Brookmere announced navigation update JT-410. "
        "The software update makes offline route export available on eight models."
    )
    with closing(open_database(tmp_path / "stories.sqlite3")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        _stored_story(db, "orbit", original)
        incoming = Publication("source", "navigation", different, _NOW)

        assert (
            find_candidates(db, incoming, now=_NOW, settings=ComparisonSettings()) == []
        )


def test_shared_bulletin_link_keeps_a_correction_with_another_notice_id(tmp_path):
    from gleanerd.config import ComparisonSettings
    from gleanerd.processing.candidates import find_candidates

    bulletin = "https://brookmere.example.org/bulletins/juniper"
    with closing(open_database(tmp_path / "stories.sqlite3")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        _stored_story(
            db,
            "release",
            "Brookmere announced release JT-410 for Juniper Track.",
            url=bulletin,
        )
        incoming = Publication(
            "source",
            "correction",
            f"Обновление JX-410: исправление к бюллетеню {bulletin}",
            _NOW,
        )
        (candidate,) = find_candidates(
            db, incoming, now=_NOW, settings=ComparisonSettings()
        )

    assert candidate.story.id == "release"
