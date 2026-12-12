# ADR 0002: Split PromQL in Python instead of a Go parser helper

Status: accepted for v0.1.0 (2026-12-12)

## Context

The spec suggests the official PromQL parser through a small Go helper. The backtest needs only the top-level structure of a rule: its set operations (`and`, `or`, `unless` with `on`/`ignoring`) and, in each leaf, a comparison against a number literal and where that literal sits in the text. Shipping a Go binary with a Python tool adds a build matrix and an install step.

## Decision

`aqa.promql` scans the expression outside strings, comments and brackets, splits it at the lowest-precedence set operator (`or`, then `and`/`unless`, left-associative), and in each leaf looks for exactly one top-level comparison with a number on one side and no `bool` or matching modifier. Anything else is an opaque leaf, queried whole. A threshold edit replaces only the literal's characters.

## Consequences

- No Go toolchain needed. Rules aqa can't split still get `for` and `keep_firing_for` sweeps, and `aqa check` lists how each rule is treated.
- Edits are textual and minimal, and every edited file is re-parsed and checked with `promtool` when available.
- If real rule sets show many opaque leaves that matter, revisit with the Go helper (or the Prometheus parser compiled to WASM).
