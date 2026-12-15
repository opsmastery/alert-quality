# Security policy

## Reporting a vulnerability

Please don't open a public issue. Report it privately through GitHub (the repository's **Security** tab, then **Report a vulnerability**) or email security@opsmastery.dev. You'll get an acknowledgement within three working days.

Leave tokens, real alert history and customer data out of the report. A synthetic reproduction is enough.

## What aqa touches

- **Read-only sources.** aqa only sends GET requests to Prometheus, Alertmanager and PagerDuty. It never creates silences, acknowledges pages or changes alerting.
- **Credentials from the environment.** Tokens are read from the environment variables named in `aqa.yaml` (`token_env`), never from flags or files, and are never written to the store, the report or logs. Error messages show the request path, not the query string.
- **Local output.** The DuckDB store and reports contain your alert history. Treat them like the history itself; the default `.gitignore` keeps them out of commits.
- **Proposals are reviewed.** `aqa propose --apply` only commits to a new branch and opens draft pull requests.

## Supported versions

Only the latest release gets fixes until v1.0.0.
