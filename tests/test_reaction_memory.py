import json
from contextlib import closing

from gleanerd.export.reaction_memory import record_reactions, restore_reactions
from gleanerd.storage import open_database


def _memory(path, *messages):
    path.write_text(json.dumps({"messages": list(messages)}))
    return path


def _message(message_id, links, reactions):
    return {
        "destination": "-100",
        "message_id": message_id,
        "links": links,
        "reactions": reactions,
    }


class Setter:
    def __init__(self):
        self.calls = []

    def set_reactions(self, destination, message_id, reactions):
        self.calls.append((message_id, reactions))


def test_only_an_identical_link_set_gets_the_latest_label(tmp_path):
    memory = _memory(
        tmp_path / "labels.json",
        _message(1, ["https://a", "https://b"], ["👎"]),
        _message(2, ["https://a", "https://b"], ["👍"]),
        _message(3, ["https://a"], None),
    )
    setter = Setter()
    restored = restore_reactions(
        memory,
        setter,
        -100,
        {
            10: ["https://b", "https://a"],
            11: ["https://a"],
            12: ["https://a", "https://b", "https://c"],
        },
    )
    assert restored == 1
    assert setter.calls == [(10, ("👍",))]


def test_sync_records_the_latest_observed_owner_reactions(tmp_path):
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        db.execute("PRAGMA foreign_keys = OFF")  # No story is needed here.
        db.execute(
            """INSERT INTO telegram_reaction_targets
            (destination, message_id, story_id, number, is_test)
            VALUES ('-100', 5, 's', 1, 1)"""
        )
        db.executemany(
            """INSERT INTO telegram_reaction_observations
            (destination, message_id, observed_at, reactions) VALUES ('-100', 5, ?, ?)""",
            [("t1", '["👍"]'), ("t2", '["👎"]')],
        )
        memory = _memory(tmp_path / "labels.json", _message(5, ["https://a"], None))
        assert record_reactions(db, memory) == 1
    (message,) = json.loads(memory.read_text())["messages"]
    assert message["reactions"] == ["👎"]
