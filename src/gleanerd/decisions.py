"""Private, revision-aware decision history. No article bodies or model replies."""

import json
from sqlite3 import Connection


# A group of versions processed together shares its first selection. Use the
# last answer for that selection (a late highlight can change it). Later
# corrections have their own decisions. Older snapshots may lack this history.
def prior_selection(number: str) -> str:
    return f"""
        SELECT d.id FROM decision_log d
        WHERE d.publication_id=p.id AND d.story_id=s.id
          AND d.story_version >= {number} AND d.story_version < s.update_number
          AND d.outcome IN ('accepted','rejected') AND d.profile_key IS NOT NULL
        ORDER BY d.story_version, d.id DESC LIMIT 1
    """


# A criterion match is advisory until suppression is actually committed.
# A repeat retains attribution but has no independent export decision.
_CURRENT = f"""
CREATE VIEW current_decisions AS
SELECT p.id AS publication_id, p.revision, p.text_hash, p.source_id, p.original_url,
       a.story_id, coalesce(old.story_version,s.update_number) AS story_version, a.contribution,
       c.decision AS criterion_decision, coalesce(c.matched, '[]') AS matched, c.rules_key,
       coalesce(old.profile_key,v.profile_key) AS profile_key,
       CASE
         WHEN p.processing_state = 'pending' THEN 'pending'
         WHEN p.skip_reason IS NOT NULL THEN 'skipped'
         WHEN c.suppressed = 1 THEN 'rejected'
         WHEN a.contribution = 'repeat' THEN 'duplicate'
         WHEN old.id IS NOT NULL THEN old.outcome
         WHEN v.story_id IS NULL THEN 'pending'
         WHEN s.topic <> '' AND s.relevance > 0 THEN 'accepted'
         ELSE 'rejected'
       END AS outcome,
       CASE
         WHEN p.processing_state = 'pending' THEN 'awaiting_processing'
         WHEN p.skip_reason IS NOT NULL THEN p.skip_reason
         WHEN c.suppressed = 1 THEN 'criteria_ignore'
         WHEN a.contribution = 'repeat' THEN 'repeat'
         WHEN old.id IS NOT NULL THEN old.reason
         WHEN v.story_id IS NULL THEN 'awaiting_selection'
         ELSE v.reason
       END AS reason,
       CASE WHEN old.id IS NOT NULL AND p.processing_state = 'processed' THEN old.topic
            WHEN v.story_id IS NOT NULL AND p.processing_state = 'processed'
                 AND p.skip_reason IS NULL THEN nullif(s.topic, '') END AS topic
FROM publications p
LEFT JOIN publication_criteria c ON c.publication_id=p.id AND c.revision=p.revision
LEFT JOIN story_sources a ON a.publication_id=p.id
LEFT JOIN stories s ON s.id=a.story_id
LEFT JOIN story_selections v ON v.story_id=s.id AND v.update_number=s.update_number
LEFT JOIN decision_log old ON old.revision=p.revision AND old.id=(
    {prior_selection("(SELECT max(u.number) FROM story_updates u WHERE u.story_id=s.id AND u.publication_id=p.id)")}
)
"""

_LOG = """
CREATE TABLE decision_log (
    id INTEGER PRIMARY KEY,
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    origin TEXT NOT NULL,
    publication_id INTEGER NOT NULL REFERENCES publications(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL, text_hash TEXT NOT NULL,
    source_id TEXT NOT NULL, original_url TEXT,
    story_id TEXT, story_version INTEGER, contribution TEXT,
    criterion_decision TEXT, matched TEXT NOT NULL, rules_key TEXT,
    profile_key TEXT, outcome TEXT NOT NULL, reason TEXT NOT NULL, topic TEXT
)
"""

_FIELDS = """publication_id, revision, text_hash, source_id, original_url,
             story_id, story_version, contribution, criterion_decision, matched,
             rules_key, profile_key, outcome, reason, topic"""


def install_decision_history(db: Connection) -> None:
    """Install inside the caller's migration transaction, including for active writers."""
    db.execute(_LOG)
    db.execute(_CURRENT)
    db.execute(
        "CREATE INDEX decisions_by_publication ON decision_log(publication_id, revision, id)"
    )
    insert = f"INSERT INTO decision_log(origin, {_FIELDS})"
    db.execute(f"""
        {insert} SELECT 'snapshot', {_FIELDS} FROM current_decisions
        WHERE outcome <> 'pending' ORDER BY publication_id
    """)
    install_triggers(db)


def upgrade_decision_history(db: Connection) -> None:
    db.execute("DROP VIEW current_decisions")
    db.execute(_CURRENT)
    install_triggers(db)


def install_triggers(db: Connection) -> None:
    insert = f"INSERT INTO decision_log(origin, {_FIELDS})"
    # Capture both branches of the selection and story-source upserts.
    for name, event, condition, scope in (
        (
            "selection",
            "INSERT ON story_selections",
            "1",
            "story_id = NEW.story_id AND story_version = NEW.update_number AND outcome IN ('accepted','rejected')",
        ),
        (
            "reselection",
            "UPDATE ON story_selections",
            "1",
            "story_id = NEW.story_id AND story_version = NEW.update_number AND outcome IN ('accepted','rejected')",
        ),
        (
            "repeat",
            "INSERT ON story_sources",
            "NEW.contribution = 'repeat'",
            "publication_id = NEW.publication_id",
        ),
        (
            "repeat_edit",
            "UPDATE ON story_sources",
            "NEW.contribution = 'repeat'",
            "publication_id = NEW.publication_id",
        ),
        (
            "skip",
            "UPDATE OF processing_state ON publications",
            "NEW.skip_reason IS NOT NULL AND NEW.processing_state='processed' AND OLD.processing_state='pending'",
            "publication_id = NEW.id",
        ),
        (
            "ignore",
            "UPDATE OF suppressed ON publication_criteria",
            "NEW.suppressed=1 AND OLD.suppressed=0",
            "publication_id = NEW.publication_id",
        ),
    ):
        db.execute(f"DROP TRIGGER IF EXISTS record_{name}")
        db.execute(f"""
            CREATE TRIGGER record_{name} AFTER {event}
            WHEN {condition}
            BEGIN
                {insert} SELECT 'live', {_FIELDS} FROM current_decisions WHERE {scope};
            END
        """)


def print_decisions(
    db: Connection,
    *,
    limit: int,
    outcome: str | None,
    publication_id: int | None,
    history: bool,
) -> None:
    """Print private JSON Lines only on the explicit review command."""
    if history:
        query = "SELECT * FROM decision_log"
    else:
        query = """
            SELECT d.*, l.id, l.recorded_at, l.origin,
                   coalesce(f.failures,0) AS comparison_failures,
                   f.reason AS last_comparison_error
            FROM current_decisions d
            LEFT JOIN comparison_failures f
                ON f.publication_id=d.publication_id AND f.revision=d.revision
            LEFT JOIN decision_log l ON d.outcome <> 'pending' AND l.id = (
                SELECT max(id) FROM decision_log
                WHERE publication_id=d.publication_id AND revision=d.revision
            )
        """
    rows = db.execute(
        f"""
        SELECT * FROM ({query})
        WHERE (? IS NULL OR outcome = ?) AND (? IS NULL OR publication_id = ?)
        ORDER BY id DESC, publication_id DESC LIMIT ?
    """,
        (outcome, outcome, publication_id, publication_id, limit),
    )
    for row in rows:
        record = dict(row)
        record["matched"] = json.loads(record["matched"])
        print(json.dumps(record, ensure_ascii=False))
