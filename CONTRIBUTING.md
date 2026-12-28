# Contributing

Thanks for helping. Issues and pull requests are welcome.

## Setup

```bash
uv venv && source .venv/bin/activate && uv pip install -e ".[dev]"
pytest -q
ruff check . && ruff format --check .
```

There is no hosted CI: the only workflow builds releases ([docs/releasing.md](docs/releasing.md)). `scripts/ci.sh` runs every check on your machine: lint, format, tests and the demo on Python 3.11, 3.12, 3.13, 3.14 and 3.15 (it needs `uv`). Run it before you open a pull request. To run it on every push, enable the hook once:

```bash
git config core.hooksPath .githooks
```

The maintainer runs `scripts/ci.sh` on each pull request before merging.

## Ground rules

- Tests come with every change. `pytest -q`, `ruff check .` and `ruff format --check .` must pass.
- Results must be deterministic: no wall-clock time, unseeded randomness or unordered iteration in anything that ends up in a report.
- Sources stay read-only, every request carries the `aqa` source tag, and a failing source fails the run. Never return partial results silently.
- aqa never changes alerting on its own. New fixes are written as proposals for a human to review.
- New dependencies need a permissive license (MIT, BSD, Apache-2.0, ISC) and a one-line reason in the PR.
- A change in public behavior updates the docs in the same PR. Hard-to-reverse decisions get an ADR in `docs/adr/`.
- Commits follow Conventional Commits with the task ID, for example `feat(backtest): sweep keep_firing_for (AQA-109)`.

Never include real alert history, customer data or credentials in issues, tests or fixtures. Synthetic data is enough.

The Dynatrace fixtures in `tests/fixtures/dynatrace/` are recorded responses with every tenant value replaced. Before committing a new one, run `python scripts/dtscrub.py scrub` on the raw capture and `python scripts/dtscrub.py check`. The test suite fails on a fixture that still holds a token, a real email or a real environment ID.

## Vendor parity rule

The opsmastery tools in active development share one list of supported observability vendors. When an adapter in one of them gets a new vendor, the others with vendor adapters are updated in the same pass: code, specs, docs, tests, vendor lists, and README or support matrices. Tools that are not in active development are not part of the pass.

- In aqa, alert and paging sources live in `src/aqa/ingest/`, one module per source, and are documented in `docs/sources.md`.
- If a vendor does not apply to a tool in the pass, its docs say so, with the reason. "Not yet" is not a reason.
- A PR that adds a vendor links the matching PRs in the other repos in the pass.
