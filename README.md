# gleanerd

gleanerd is a proposed personal news daemon for a Mac mini M1. It collects selected Telegram channels and RSS/Atom feeds, groups Russian and English coverage of the same event, and publishes digests to owner-managed private Telegram channels, one per topic, with links to the original publications. Digest entries and processing summaries use the language of the original publication. A reader can describe interests and exceptions in a local profile. Substantive updates and corrections remain visible as a story develops.

The design targets one user, Python with uv, local SQLite storage, embedded source adapters and a local OpenAI-compatible model endpoint. This repository currently contains the design and implementation backlog.

- [Architecture and data flow](docs/CODEBASE.md)
- [Staged implementation tasks](TODO.md)
- [Project constraints for contributors and agents](AGENTS.md)
- [License](LICENSE)
