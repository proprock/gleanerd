# gleanerd

gleanerd is a proposed personal news daemon for a Mac mini M1. It collects selected Telegram channels and RSS/Atom feeds, groups Russian and English coverage of the same event, and publishes digests to owner-managed private Telegram channels, one per topic, with links to the original publications. Digest entries and processing summaries use the language of the original publication. A reader can describe interests and exceptions in a local profile. Substantive updates and corrections remain visible as a story develops.

The design targets one user, Python with uv, local SQLite storage, embedded source adapters and a local OpenAI-compatible model endpoint. The local CLI currently supports a single application cycle.

- [Architecture and data flow](docs/CODEBASE.md)
- [Staged implementation tasks](TODO.md)
- [Project constraints for contributors and agents](AGENTS.md)
- [License](LICENSE)

## Run locally

Use Python 3.15 and uv 0.13.10 or newer. From a fresh checkout with those tools
installed, run an empty cycle without network access:

```sh
config=$(mktemp)
uv run --offline --locked --no-dev gleanerd --config "$config"
rm "$config"
```

The command prints `Received 0 items.` and exits successfully. Python callers
can use `gleanerd.app.run_cycle`.

Run the development checks with:

```sh
uv sync --locked
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked ty check
uv run --locked pytest
```
