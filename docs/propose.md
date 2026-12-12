# Proposals and pull requests

`aqa propose` reads `report.json` and the rule files and writes, under `--out` (default `aqa-out/proposals/`):

| File | Contents |
| --- | --- |
| `rules/<path>` | Each changed rule file, mirrored from the common root of `rule_files` |
| `alertmanager-inhibit-rules.yaml` | Inhibitions for duplicate pairs, to add to `alertmanager.yml` |
| `PR.md` | The pull request title and description: every change with its evidence and backtest table |
| `changes.json` | The same changes, machine-readable |

Your rule files are not touched.

## What gets changed

- **Demote** (never actioned): sets `propose.demote_label` to `propose.demote_to` (`severity: ticket`). Routing on that label is yours.
- **Tune** (self-resolving, flapping, threshold inside normal range): the backtested threshold, `for` and `keep_firing_for`. A threshold is changed by replacing the number literal in the expression; nothing else in the expression moves.
- **Inhibit** (duplicate): written as an Alertmanager snippet, not applied to any config.
- **Delete**: never written. On high confidence the PR text says deletion is an option for the team.

Edits go through a round-trip YAML parser, so comments, key order and block-style expressions are kept. Every changed file is re-parsed, every expression re-split, and `promtool check rules` runs when it is on your PATH. A failure stops the proposal.

## Applying

```bash
aqa propose --apply --repo ../alert-rules                       # new branch + commit
aqa propose --apply --repo ../alert-rules --open-pr github      # also push and open a draft PR (gh)
aqa propose --apply --repo ../alert-rules --open-pr gitlab      # draft merge request (glab)
```

`--apply` refuses a work tree with uncommitted changes and an existing branch name. It creates `aqa/alert-fixes-<window end>` (or `--branch`) from the current HEAD, writes the files, and commits. It never commits to or pushes the branch you were on. `--open-pr` pushes the new branch to `origin` and opens a **draft**, so a human always reviews and merges.
