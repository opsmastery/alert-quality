# ADR 0001: Python, DuckDB and one store file per analysis

Status: accepted (2026-12-12)

## Context

The spec picks Python for the core and CLI (same ecosystem as Incident Replay Bench, fast iteration on analysis) and a DuckDB file per analysis. The prototype stored rows in DuckDB but analysed nothing, and fell back to sample data when a source failed.

## Decision

- Python 3.11+ (the floor was raised from 3.10 on Dec 28, 2026), two core dependencies: `duckdb` (MIT) and `ruamel.yaml` (MIT). HTTP uses the standard library, so there is no `requests`, `pandas` or `click`.
- `aqa ingest` writes one DuckDB file for one window. It clears the file first and writes the window last: a store without a window is an unfinished ingest, and `aqa report` refuses it.
- Analysis loads the store into dataclasses and works in Python. The data for one team's 30 days fits in memory easily, and plain Python keeps results deterministic.
- Any source failure fails the run. No sample data outside `aqa demo`.

## Consequences

Re-running a report never re-reads the sources. Backtests still query Prometheus, once per rule leaf. A single-binary build for air-gapped clients (an open question in the spec) is not addressed; PyInstaller or a Go port of the engine are the options when a client needs it.
