# Personal pilot runbook

Run the pilot from one checkout on the Mac that will keep the SQLite files
and Telethon session. Start with one owner-selected RSS or Atom feed and one
Telegram broadcast channel the account has joined. Use sources you are allowed
to store and process. Choose one or two topic keys and write down which
owner-managed private channel should receive each topic.

## Configure the checkout

From the repository root, install the locked runtime and prepare the local
directory:

```sh
uv sync --locked --no-dev
umask 077
mkdir -p .local/logs .local/backups
chmod 700 .local .local/logs .local/backups
if [ ! -e .local/config.toml ]; then
    cp config.example.toml .local/config.toml
fi
touch .local/pilot.env
chmod 600 .local/config.toml .local/pilot.env
```

Edit `.local/config.toml`. Replace the synthetic source references, enable the
chosen entries and configure their processing permissions. Set topic terms
and interest rules that will match a pilot item. The example uses
`processing = "local"` for both sources. Keep the optional
`[export.schedule]` section commented out until the preview has been checked.

For a Telegram input URL, include the `https://` prefix. A public username
or numeric Bot API channel ID can also be used as described in the README.

Put the following variables in `.local/pilot.env` as shell assignments with
quoted values. Use a local editor so the values stay out of terminal history.

- `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` come from [Telegram's API development tools instructions](https://core.telegram.org/api/obtaining_api_id).
- `GLEANERD_TELEGRAM_BOT_TOKEN` comes from [BotFather](https://core.telegram.org/bots/tutorial#obtain-your-bot-token). The listener uses your user account and has its own credentials.
- `GLEANERD_MODEL_API_KEY` is optional when the configured model server requires authentication.

Uncomment the assignments you need and replace the empty values in the
template. Handle the values in the file only.

## Sign in to Telegram

Join each input broadcast channel with your Telegram user account before
initializing the session. The sign-in script loads `.local/pilot.env` directly.
Run it in a terminal to enter the phone number, login code and any two-step
verification password when prompted.

```sh
umask 077
cp scripts/sign-in-telegram.py .local/sign-in-telegram.py
./.venv/bin/python .local/sign-in-telegram.py
```

Reading dialogs lets Telethon cache private channel identities for later
lookups by ID. Keep `.local/telegram.session` and its sidecars private. See
[Telethon's session documentation](https://docs.telethon.dev/en/stable/concepts/sessions.html).

## Start the local model

Start your OpenAI-compatible inference server with a loopback listener. In
`.local/config.toml`, set `model.endpoint` to its API base, such as
`http://127.0.0.1:8080/v1`. Set `model.name` to the identifier reported by
that server and keep `timeout_seconds = 20` for the first run. Use the
server's model listing or startup output to confirm the identifier. For Ollama
running on its default port, `curl -fsS http://127.0.0.1:11434/v1/models` lists
the local models. Any
non-loopback endpoint requires HTTPS and per-source external permission.

## Configure the output channels

In Telegram, create a private broadcast channel for each enabled topic and
add the export bot as an administrator with permission to post messages.
Copy a private post link from each channel and use it in
`export.telegram.channels` under the corresponding topic key. A numeric
Bot API channel ID also works. A private post link looks like
`https://t.me/c/1234567890/42`. The middle component identifies the channel.
See [Telegram's channel permissions guide](https://telegram.org/tour/channels).

## Verify ingestion and preview with delivery disabled

Create the owner-only wrapper below if it is missing. It loads the credentials
for each invocation, including commands run from a new terminal.

```sh
umask 077
if [ ! -e .local/run-gleanerd ]; then
    cat > .local/run-gleanerd <<'SH'
#!/bin/sh
set -eu
umask 077
set -a
. ./.local/pilot.env
set +a
exec ./.venv/bin/gleanerd --config .local/config.toml "$@"
SH
    chmod 700 .local/run-gleanerd
fi
```

Start the listener in a foreground terminal:

```sh
.local/run-gleanerd --listen-telegram
```

In a second terminal, run:

```sh
.local/run-gleanerd
.local/run-gleanerd --status
.local/run-gleanerd --preview-digest
```

The normal cycle polls RSS, groups pending Telegram and RSS items, and runs
topic selection. In status, check the last successful fetch and the pending
count. In preview, find a selected item and verify the corresponding
`topic → destination` header and stored source link. If configuring from a
private post link, compare against the normalized Bot API channel ID rather
than the post ID. For ordinary channel IDs it is
`-(1000000000000 + channel_id)`.
[Telegram Bot API dialog IDs](https://core.telegram.org/api/bots/ids#supergroup-channel-ids)

For the restart check, stop the foreground listener with Ctrl-C. Record the
source cursor using the read-only query below. Wait for a new post from a
selected channel while the listener is stopped, then run the same listener
command again with the same session and application database. Check that the
cursor advanced and the missed post is stored. The query displays source keys,
cursors and counts. Keep it local.

```sh
sqlite3 -readonly .local/gleanerd.sqlite3 "
SELECT s.id, s.cursor, count(p.id)
FROM sources AS s LEFT JOIN publications AS p ON p.source_id = s.id
WHERE s.kind = 'telegram'
GROUP BY s.id ORDER BY s.id;"
```

Repeat the cycle and preview after the restart. Record the checked source keys,
the recovered post ID, and the expected and displayed topic destination in
private notes. Preview remains available without a delivery schedule.

## Run under launchd

Use two per-user LaunchAgents while the Mac account is logged in. One maintains
the Telegram listener and the other runs a cycle every five minutes. Install
them after the foreground checks. Leave the schedule disabled until the
preview destination is confirmed.

From the checkout, generate the agent files. The property lists contain
only paths and arguments. The wrapper from the foreground check supplies the
local environment.

```sh
umask 077
./.venv/bin/python - "$HOME/Library/LaunchAgents" <<'PY'
import plistlib
import sys
from pathlib import Path

root = Path.cwd()
agents = Path(sys.argv[1])
agents.mkdir(parents=True, exist_ok=True)
jobs = (
    ("local.gleanerd.telegram", ["--listen-telegram"], {"KeepAlive": True, "ThrottleInterval": 30}),
    ("local.gleanerd.cycle", [], {"StartInterval": 300}),
)
for label, arguments, trigger in jobs:
    logfile = root / ".local" / "logs" / f"{label}.log"
    logfile.touch(mode=0o600)
    config = {
        "Label": label,
        "WorkingDirectory": str(root),
        "ProgramArguments": ["/bin/sh", str(root / ".local/run-gleanerd"), *arguments],
        "RunAtLoad": True,
        "StandardOutPath": str(logfile),
        "StandardErrorPath": str(logfile),
        **trigger,
    }
    filename = agents / f"{label}.plist"
    with filename.open("wb") as file:
        plistlib.dump(config, file)
PY
```

Stop the foreground listener before loading the agents. Validate and load the
property lists as the logged-in user:

```sh
domain="gui/$(id -u)"
agents="$HOME/Library/LaunchAgents"
plutil -lint "$agents/local.gleanerd.telegram.plist" "$agents/local.gleanerd.cycle.plist"
launchctl bootstrap "$domain" "$agents/local.gleanerd.telegram.plist"
launchctl bootstrap "$domain" "$agents/local.gleanerd.cycle.plist"
launchctl print "$domain/local.gleanerd.telegram"
launchctl print "$domain/local.gleanerd.cycle"
```

Once the restart and preview checks pass, enable `[export.schedule]` and
choose a local time and IANA time zone. The cycle loads the file on each run
and can send the daily edition when due. Inspect delivery state with
`--status`. Use the following commands to stop the jobs before maintenance
or restore:

```sh
domain="gui/$(id -u)"
launchctl bootout "$domain/local.gleanerd.cycle"
launchctl bootout "$domain/local.gleanerd.telegram"
```

See [Apple's launchd guide](https://support.apple.com/guide/terminal/script-management-with-launchd-apdc6c1077b-5d5d-4d35-9c19-60f2397b2369/mac).

## Inspect processing milestones

Each normal CLI cycle writes one JSON record to stderr with
`event` set to `processing_cycle`. Launchd collects it in the same file as the
human-readable cycle output. Show the most recent records from the repository root:

```sh
grep -F '"event": "processing_cycle"' .local/logs/local.gleanerd.cycle.log | tail -n 5
```

The `cycle_id` identifies the run. `started_at` and `ended_at` are UTC timestamps.
For each stage, they mark the first start and last end. `elapsed_ms` adds time
spent in the stage across its `runs`. Parent and child stages overlap, so use
the cycle's top-level elapsed time for overall duration. Stages that were
skipped may be absent. RSS ingestion is measured in the cycle. The live
Telegram listener runs separately.

Use the `exact_copy_batch` and `exact_copy_history` stages to compare
`checked` and `matches` with successful exact links
(`linked_with_forward` and `linked_without_forward`). The match counters
describe attempts and may include retries. The link counters describe results
saved without a model comparison for that publication. The legacy CLI tally
runs a separate batch check timed as `exact_copy_batch_summary`. The grouping stage
also counts changed forwards when the original referenced in Telegram
metadata is present locally. The comparison stage tracks saved model repeats
whose stored text differs from the matched publication.

Compare deferred publication and profile-selection counts with model request
counts and failures in `model_comparison`, `model_selection`, and
`model_excerpt`. Failures use the fixed categories `timeout`,
`invalid_input`, `invalid_response`, `policy`, and `unavailable`. The comparison
stage also reports `invalid_response_*` counts for malformed JSON, an
invalid response envelope, a size limit, an invalid decision or invalid
story and publication references. Each count contributes to the same
`invalid_response` failure total, and the publication remains eligible for
retry. The JSON contains timing and aggregate counts. Publication text,
prompts, source links, credentials, and session data are omitted.

The additional stage `details` counters preserve the original `counts`
and `failures`. In grouping, `retrieved_N` counts lexical shortlist sizes
before adding an edit target and `authorized_N` counts permitted candidates
for an authorized input. The final bucket includes five or more. Evidence
counts can overlap. `comparison_bypassed` counts ordinary standalone decisions
after retrieval. Exact links and criteria suppressions have separate counts.
The criteria cache distinguishes database hits from shared batch results.

For each queue, `pending_before` and `pending_after` cover the entire queue.
Oldest age in seconds uses the input retrieval time at the stage reference
clock, including for a story awaiting reselection. It does not measure time
since a profile change. Fresh and retry attempts reflect batch order.
Grouping `completed` counts successful revisions including suppressed items.
A profile change alone no longer queues selections. The legacy profile invalidation count applies only within independently pending work.

The comparison stage records `submitted_N`, compacted character totals by
role, truncated inputs and validated outcomes. Each timed model run enters
one latency bucket (upper bounds of 1, 5, 15, 30 and 60 seconds, then 60 or
more). Token totals cover responses with usable prompt and completion usage.
`usage_missing` counts parsed envelopes without usable usage. A timeout has
no envelope.

## Back up and recover the application database

The application database is `.local/gleanerd.sqlite3`. Use SQLite's backup
API to make a consistent snapshot while writers are active. This does not
copy Telethon's credentials or reader's separately managed feed cache.

```sh
umask 077
./.venv/bin/python - <<'PY'
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

source = Path(".local/gleanerd.sqlite3").resolve()
backup_dir = Path(".local/backups")
stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
backup = backup_dir / f"gleanerd-{stamp}.sqlite3"
with closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as origin:
    with closing(sqlite3.connect(backup)) as target:
        origin.backup(target)
print(backup)
PY
```

Check the proposed backup with
`sqlite3 -readonly /path/to/backup.sqlite3 'PRAGMA integrity_check;'`.
Before a restore, stop both agents and any foreground jobs. Disable scheduled
export in the local TOML. Preserve the current database and any `-wal`,
`-shm` or `-journal` sidecars together in a private recovery directory.
Copy the checked backup to `.local/gleanerd.sqlite3` and run `--status`.
Compare the restored delivery records with Telegram before resuming export.
An older backup may lack keys for parts already accepted by Telegram. Leave
export disabled if that history is unresolved. See [SQLite's backup API](https://sqlite.org/backup.html).

## Verification record

The offline rehearsal used a synthetic SQLite database and a private
temporary directory. Both generated agents passed `plutil -lint`. The
wrapper displayed source status, the expected normalized Telegram destination
and the stored source link. The backup could be reopened with its cursor
intact and passed `PRAGMA integrity_check`. Existing offline tests also
exercised the listener fixture, cursor recovery after reopening the database,
and preview without sending.

The direct sign-in command was also checked in a fresh process, both with
synthetic assignments in `pilot.env` and with the assignments absent.
The selected RSS feed was retrieved into a temporary database, and a
synthetic request to local inference passed the application response checks.

The live pilot verified listener startup and restart with the same signed-in
session and application database. An isolated database with a cursor before a
known post recovered that post once, without changing the live cursor. The
preview matched the owner's dedicated test channel. Telegram confirmed the
bot's posting permission and accepted one synthetic part through the export
pipeline. Repeating that export sent zero additional messages. Scheduled
delivery was disabled throughout the check.

## Outage rehearsal

The rehearsal ran the application with two synthetic RSS feeds served on
loopback, a temporary feed cache and a temporary application database. It
used the pilot's Ollama model and did not connect to Telegram.

- One feed returned HTTP 503. The other feed continued to ingest and process
  a revised item. Operator status preserved the failed feed's last successful
  refresh and reported a five-minute retry. After the simulated retry deadline,
  a successful refresh cleared the error.
- During that recovery cycle, the model endpoint pointed to a loopback port
  with no listener. Ingestion saved the revised item and left it pending.
  With the configured model endpoint restored, the next cycle processed that
  item without importing it again. The pending count returned to zero, the
  database held the expected three unique publications, and the integrity
  check passed.
- Captured rehearsal logs and status output did not contain the synthetic RSS
  URL token or article body marker. A point-in-time scan of pilot application
  logs and the official Ollama server log found none of the checked
  credentials, encoded session keys or 64-byte prefixes of stored publication
  bodies. The scan does not check arbitrary excerpts.

The listener and five-minute cycle were started for the two initial pilot
sources with scheduled delivery disabled. The observation needed for 5.4
starts when the full intended source set is active. Collect seven consecutive
days of normal ingestion and processing before choosing a retention policy
and running the aged-data rehearsal. See [the blocking condition](../TODO.md).

### Checking the candidate limit and retries

When the configured limit is below five, grouping measures the next
ranks through five from the same retrieval pass. Only the configured
shortlist reaches comparison, including the prioritized edit target.
`outside_limit` counts omitted slots and `outside_groups` affected inputs.
The overlapping `outside_identifier_groups`, `outside_link_groups` and
`outside_name_date_groups` describe evidence, not validated misses.

Model details include `failed_ms`, `failed_fresh` and `failed_retry`.
Comparison reports `failed_candidates_N` and `invalid_story`,
`invalid_incoming`, `invalid_support` and `invalid_id_set`. Selection
validation distinguishes shape, topic, tags, relevance and reason.
Selection queue causes are retry, unselected and version.
Unselected includes explicit invalidations after a late highlight.
`direct_excerpts` counts direct
rendering. Criteria groups record `ignore_empty`, `ignore_weak` or
`ignore_protected`. Only actual suppressions count as suppressed.

### Comparison recovery in schema 14

Back up SQLite before opening the database with the updated checkout.
The upgrade starts the new comparison counters at zero, even for old
pending work. The queue's existing attempt count includes outages and
continues to determine scheduling. Only comparison timeouts and invalid
responses use the three-attempt allowance. `model_comparison.details.alias_requests`
counts calls using request-local publication IDs, including retries.
`grouping.details` counts committed `comparison_fallback`,
`denial_conflict`, `location_conflict` and `series_conflict` contributions. Review them using
the current decision view and the history command after selection.
`grouping.details.lower_rank_confirmations` counts additional comparisons of
lower-ranked repeat matches; `lower_rank_rejections` counts those left separate.
`grouping.details.late_highlights` counts previous ordinary selections
invalidated by a new highlight on an unsent version. Further highlights
on an already prioritized version retain attribution without another
selection request. A changed version still requires selection.

### Read-only diagnostics during a live cycle

Finish reading and close the live connection before calling a model or
Telegram. For a small sample materialize the bounded rows first. For
repeated local queries use an in-memory SQLite backup. Do not iterate a
live SELECT across slow calls. Even a read-only cursor can block a commit
with the pilot's rollback journal. On 12 December one cycle failed while
deferring a selection during a diagnostic probe. An isolated two-connection
test reproduced the lock with an unfinished cursor and allowed the write
after consuming the rows. Subsequent cycles resumed the pending queue.

### Telegram album rollout in schema 15

Back up SQLite before opening the database with the new checkout. Restart
the listener and cycle together. Schema 15 adds membership and media
delivery tables without a history import. The pilot migration on a copy
retained 1,565 publications and passed integrity and foreign-key checks.
For an album without output inspect counts without exposing captions.

```sql
SELECT count(*) AS members, sum(length(trim(caption)) > 0) AS captions,
       count(anchor) AS linked, max(dirty) AS waiting, blocked_reason
FROM telegram_album_members
GROUP BY source_id, group_id, blocked_reason;
```

Check delivery status separately for text and copied media. A bot without
access to the source may only deliver text and links. Review uncertain
copies at the destination. Do not resend the article.

On 12 December the restarted listener stored four members with one caption.
The 14:30 UTC cycle linked all four to one processed publication at revision
one. Both queues were empty. No delivery was staged or sent in this check.
