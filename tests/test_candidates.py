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


def _stored_story(db, key, text, *, fetched_at=None, url=None, links=()):
    save_publication(
        db,
        Publication(
            "source", key, text, fetched_at or _NOW, original_url=url, links=links
        ),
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


def test_adaptive_ranking_prioritizes_release_over_shared_directory_links(tmp_path):
    from gleanerd.processing.candidates import find_candidates

    config_file = tmp_path / "config.toml"
    config_file.write_text("[processing]\nadaptive_candidates = true\n")
    config = load_config(config_file)
    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        footer = "https://example.org/news https://example.org/feed"
        for i in range(6):
            _stored_story(
                db,
                f"unrelated-{i}",
                f"Vendor announces product launch Other-{i} {footer}",
            )
        _stored_story(db, "release", "The new device is available under XR-457.")
        incoming = Publication(
            "source", "next", f"Vendor announces product launch XR-457 {footer}", _NOW
        )
        matches = find_candidates(db, incoming, now=_NOW, settings=config.comparison)
        assert [c.story.id for c in matches] == ["release"]


def test_adaptive_ranking_does_not_infer_a_repeat_from_a_common_footer(tmp_path):
    from gleanerd.processing.candidates import find_candidates

    config_file = tmp_path / "config.toml"
    config_file.write_text("[processing]\nadaptive_candidates = true\n")
    config = load_config(config_file)
    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        footer = "https://example.org/news"
        for i in range(4):
            _stored_story(db, f"other-{i}", f"Transport route {i} {footer}")
        unrelated = Publication(
            "source", "next", f"Solar flare reported {footer}", _NOW
        )
        assert not find_candidates(db, unrelated, now=_NOW, settings=config.comparison)
        forward = Publication(
            "source", "forward", "More details", _NOW, forward_reference=footer
        )
        assert find_candidates(db, forward, now=_NOW, settings=config.comparison)


def test_adaptive_settings_reject_a_string(tmp_path):
    import pytest

    from gleanerd.config import ConfigError

    config = tmp_path / "config.toml"
    config.write_text('[processing]\nadaptive_candidates = "false"')
    with pytest.raises(ConfigError, match="adaptive_candidates"):
        load_config(config)


def test_adaptive_ranking_keeps_lexical_order_when_only_words_match(tmp_path):
    from gleanerd.config import ComparisonSettings
    from gleanerd.processing.candidates import find_candidates

    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        for index in range(6):
            _stored_story(db, str(index), "river water flooding bridge warnings")
        _stored_story(db, "z", "coast salvage rescue")
        query = Publication(
            "source",
            "new",
            "river water flooding bridge warnings coast salvage rescue",
            _NOW,
        )
        ordinary = find_candidates(db, query, now=_NOW, settings=ComparisonSettings())
        adaptive = find_candidates(
            db, query, now=_NOW, settings=ComparisonSettings(adaptive_candidates=True)
        )
        assert adaptive == ordinary


def test_candidate_limit_caps_submitted_candidates(tmp_path):
    from gleanerd.model import ModelClient, ModelSettings, ModelTimeout
    from gleanerd.processing.pipeline import process_batch

    config = tmp_path / "short.toml"
    config.write_text(
        '[processing]\ncandidate_limit=2\n[sources.source]\nprocessing="local"\n'
    )
    settings = load_config(config)
    calls = []

    class Endpoint(ModelClient):
        def compare(self, incoming, candidates, **kwargs):
            calls.append(len(candidates))
            raise ModelTimeout("Synthetic timeout")

    with closing(open_database(tmp_path / "short.db")) as db:
        save_source(db, Source("source", "rss", "https://example.org"))
        for i in range(5):
            _stored_story(db, str(i), f"Line AX-221 report {i}")
        save_publication(
            db, Publication("source", "next", "Correction to AX-221.", _NOW)
        )
        process_batch(
            db,
            settings,
            Endpoint(ModelSettings("http://127.0.0.1:8080/v1", "test")),
            now=_NOW,
            limit=1,
        )
        assert calls == [2]


def test_explicit_origin_then_matching_notice_outrank_footer(tmp_path):
    from gleanerd.config import ComparisonSettings
    from gleanerd.processing.candidates import find_candidates

    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        footer = "https://example.org/news https://example.org/feed"
        origin = "https://example.org/report"
        _stored_story(db, "source-report", "Station status.", url=origin)
        _stored_story(db, "notice", "Network XR-457 opened.")
        for i in range(3):
            _stored_story(db, f"other-{i}", f"Another project XR-{i} {footer}")
        incoming = Publication(
            "source",
            "next",
            f"Correction XR-457 {footer}",
            _NOW,
            forward_reference=origin,
        )
        matches = find_candidates(
            db, incoming, now=_NOW, settings=ComparisonSettings(candidate_limit=2)
        )
        assert [c.story.id for c in matches] == ["source-report", "notice"]


def test_a_hidden_link_shortlists_a_retelling_in_other_words(tmp_path):
    from gleanerd.processing.candidates import find_candidates

    config_file = tmp_path / "config.toml"
    config_file.write_text("")
    config = load_config(config_file)
    repo = "https://github.com/example/repo-sync"

    with closing(open_database(tmp_path / "stories.sqlite3")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        _stored_story(
            db,
            "first",
            "Removed apps return to phones with a permanent signature.",
            links=(repo,),
        )
        incoming = Publication(
            "source",
            "second",
            "A tool re-signs deleted store applications for good.",
            _NOW,
            links=(repo,),
        )
        save_publication(db, incoming)

        matches = find_candidates(db, incoming, now=_NOW, settings=config.comparison)

        assert [match.evidence.links for match in matches] == [(repo,)]
