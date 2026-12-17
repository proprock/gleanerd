from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from gleanerd.config import TRASH_TOPIC, Config, ConfigError, load_config
from gleanerd.decisions import IGNORE_REASON
from gleanerd.export.delivery import stage_edition
from gleanerd.export.trash import trash_parts
from gleanerd.publications import Publication
from gleanerd.storage import (
    CriterionEvaluation,
    Source,
    Story,
    StorySelection,
    open_database,
    pending_publications,
    save_criterion_evaluation,
    save_processing_result,
    save_publication,
    save_source,
    save_story_selection,
)

_NOW = datetime(2026, 12, 15, 8, tzinfo=UTC)
_TRASH = -1001234567890
_CONFIG = Config(trash=True, destinations={TRASH_TOPIC: _TRASH})
_CONFIG = replace(_CONFIG, comparison=replace(_CONFIG.comparison, lookback_hours=0))


@pytest.fixture
def db(tmp_path):
    with closing(open_database(tmp_path / "pilot.db")) as db:
        save_source(db, Source("inbox", "telegram", "1234"))
        yield db


def _pending(db, number, text):
    save_publication(
        db,
        Publication("inbox", str(number), text, _NOW, f"https://t.me/c/1234/{number}"),
    )
    (item,) = pending_publications(db, limit=1)
    return item


def _ignore(db, item):
    """Reject the item's own story because it matched an ignore criterion."""
    story = f"ignored-{item.id}"
    save_criterion_evaluation(db, item, "rules", CriterionEvaluation("ignore", ("ad",)))
    save_processing_result(
        db, item, Story(story, "Preview", "", 0, 1), contribution="original"
    )
    save_story_selection(
        db,
        StorySelection(story, "", (), 0.0, IGNORE_REASON),
        number=1,
        profile_key="v1",
    )


def _advert(db):
    _ignore(db, _pending(db, 1, "Buy <our> course today"))


def _off_topic(db):
    item = _pending(db, 2, "Local football results")
    save_processing_result(
        db,
        item,
        Story("story", "Preview", "", 0, 1),
        contribution="original",
        record_update=True,
    )
    save_story_selection(
        db,
        StorySelection("story", "", (), 0.0, "No topic matched."),
        number=1,
        profile_key="v1",
    )


def test_rejected_publications_go_to_trash_once_with_their_reason(db):
    _advert(db)
    _off_topic(db)

    parts = trash_parts(db, _CONFIG, now=_NOW, limit=10)

    assert [(p.topic, p.destination, p.rejected) for p in parts] == [
        (TRASH_TOPIC, _TRASH, ((1, 1),)),
        (TRASH_TOPIC, _TRASH, ((2, 1),)),
    ]
    assert "Buy &lt;our&gt; course today" in parts[0].html
    assert '<a href="https://t.me/c/1234/1">' in parts[0].html
    assert parts[0].html.endswith("#ignore ad")
    assert parts[1].html.endswith("#rejected No topic matched.")
    assert stage_edition(db, "manual/1", parts, now=_NOW)
    assert trash_parts(db, _CONFIG, now=_NOW, limit=10) == []


def test_trash_is_off_by_default(db):
    _advert(db)

    assert trash_parts(db, replace(_CONFIG, trash=False), now=_NOW, limit=10) == []


def test_accepted_story_is_not_trash(db):
    item = _pending(db, 3, "Kernel release")
    save_processing_result(
        db,
        item,
        Story("kernel", "Preview", "", 0, 1),
        contribution="original",
        record_update=True,
    )
    save_story_selection(
        db,
        StorySelection("kernel", "it.os", (), 1.0, "Matched os"),
        number=1,
        profile_key="v1",
    )

    assert trash_parts(db, _CONFIG, now=_NOW, limit=10) == []


def test_trash_config_creates_a_channel_or_uses_one(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("")
    default = load_config(path)
    assert not default.trash and TRASH_TOPIC not in default.managed_topics

    path.write_text("[export.trash]\nenabled = true\n")
    config = load_config(path)
    assert config.trash and config.managed_topics == {TRASH_TOPIC: "SPAM"}

    path.write_text("[export.trash]\nenabled = true\nchannel = -1001234567890\n")
    config = load_config(path)
    assert config.destinations == {TRASH_TOPIC: -1001234567890}
    assert -1001234567890 in config.export_channels and not config.managed_topics

    path.write_text(
        "[telegram.folders.news]\ntitle = 'News'\n"
        "[telegram.folders.news.topics.spam]\ntitle = 'SPAM'\n"
        "[export.trash]\nenabled = true\n"
    )
    with pytest.raises(ConfigError, match="also a topic title"):
        load_config(path)


def test_a_fixed_folder_post_without_its_marker_goes_to_trash(db):
    from gleanerd.config import TelegramFolder
    from gleanerd.preferences import select_stories

    config = replace(
        _CONFIG,
        sources={"inbox": {"processing": "local", "folder": "mirror"}},
        topics={"mirror.all": {"title": "Mirror", "fixed": True}},
        topic_folders={"mirror.all": "mirror"},
        telegram_folders={
            "mirror": TelegramFolder("Mirror", "local", fixed=True, require=("Digest",))
        },
    )
    item = _pending(db, 3, "An ordinary channel post")
    save_processing_result(
        db,
        item,
        Story("plain", "An ordinary channel post", "", 0, 1),
        contribution="original",
        record_update=True,
    )
    assert select_stories(db, config, client=None, limit=1) == 1

    (part,) = trash_parts(db, config, now=_NOW, limit=10)

    assert part.rejected == ((item.id, 1),)
    assert "No required marker" in part.html


def test_an_owner_reaction_on_a_trash_post_marks_its_rejection(db, capsys):
    from gleanerd.decisions import print_decisions
    from gleanerd.export.delivery import dispatch_pending
    from gleanerd.reactions import rejection_reactions, sync_reactions

    class Sender:
        def send(self, destination, html, /):
            return 77

    class Reader:
        def read_reactions(self, destination, ids):
            assert (destination, ids) == (_TRASH, (77,))
            return {77: "👎"}

    _advert(db)
    parts = trash_parts(db, _CONFIG, now=_NOW, limit=10)
    assert stage_edition(db, "manual/1", parts, now=_NOW)
    assert dispatch_pending(db, Sender(), clock=lambda: _NOW).sent == 1
    assert sync_reactions(db, (_TRASH,), Reader(), now=_NOW).changed == 1

    assert rejection_reactions(db) == {(1, 1): "👎"}
    print_decisions(db, limit=5, outcome="rejected", publication_id=None, history=False)
    (line,) = capsys.readouterr().out.splitlines()
    assert '"owner_reaction": "👎"' in line and '"owner_meaning": "no"' in line


def test_a_trash_post_deleted_unmarked_shows_the_owners_agreement(db, capsys):
    from gleanerd.decisions import print_decisions
    from gleanerd.export.delivery import dispatch_pending
    from gleanerd.reactions import record_trash_agreements, trash_agreements

    class Sender:
        def send(self, destination, html, /):
            return 77

    _advert(db)
    parts = trash_parts(db, _CONFIG, now=_NOW, limit=10)
    assert stage_edition(db, "manual/1", parts, now=_NOW)
    assert dispatch_pending(db, Sender(), clock=lambda: _NOW).sent == 1
    record_trash_agreements(db, _TRASH, (77,), {77: None}, _NOW.isoformat())

    assert trash_agreements(db) == {(1, 1)}
    print_decisions(db, limit=5, outcome="rejected", publication_id=None, history=False)
    (line,) = capsys.readouterr().out.splitlines()
    assert '"owner_meaning": "yes (deleted unmarked)"' in line
    assert "owner_reaction" not in line


def test_rejections_of_a_delete_source_stay_out_of_trash(db):
    save_source(db, Source("noisy", "telegram", "5678"))
    save_publication(db, Publication("noisy", "9", "Buy more", _NOW, None))
    (noisy,) = pending_publications(db, limit=1)
    _ignore(db, noisy)
    kept = _pending(db, 2, "Buy this too")
    _ignore(db, kept)
    config = replace(_CONFIG, sources={"noisy": {"rejected": "delete"}})

    # The older deleted rejection must not use up the batch limit.
    (part,) = trash_parts(db, config, now=_NOW, limit=1)

    assert part.rejected == ((kept.id, 1),)


@pytest.mark.parametrize("value", ["'drop'", "true"])
def test_unknown_rejected_destination_is_a_config_error(tmp_path, value):
    path = tmp_path / "config.toml"
    path.write_text(
        "[sources.inbox]\nkind = 'telegram'\nchannel = -1001234567890\n"
        f"rejected = {value}\n"
    )
    with pytest.raises(ConfigError, match='rejected as "trash" or "delete"'):
        load_config(path)
