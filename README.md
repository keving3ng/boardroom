# Boardroom

Decision log, OKRs and high-level reporting for the keglab software factory. Workbench keeps engineering tasks and velocity.

This repository is public. It must never contain secrets, tokens, internal hostnames, IP addresses or personal identifiers. Configuration comes from environment variables and the vault.

## API

- `GET /healthz`, `GET /readyz`: health checks.
- `GET /decisions`, `POST /decisions` with `title`, `decision`, optional `rationale` and `decided_on` (YYYY-MM-DD, default today).
- `GET /okrs`, `POST /okrs` with `objective`, `key_result`, `target`, `target_date`, optional `unit` and `baseline`.
- `GET /okrs/{id}/values`, `POST /okrs/{id}/values` with `day` and `value`: one value per OKR per day; posting the same day again replaces it.

Run tests with `python3 -m unittest discover -s tests`.
