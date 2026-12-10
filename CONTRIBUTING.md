# Contributing

Bug reports and focused pull requests are welcome. For anything larger than a small fix, open an issue first so we can agree on the scope.

## Development

Requires Python 3.13+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pytest
```

Work on a branch (`feat/…`, `fix/…`, `docs/…`), keep commits focused, and use [Conventional Commits](https://www.conventionalcommits.org/) messages such as `fix: handle missing PATH entries`. Add a test for any behaviour you change and note user-visible changes in `CHANGELOG.md`.
