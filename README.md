# Halden Trail — Daily Overdue Loan Checker

**Product ID:** `prod-halden-trail-909d82ec`  
**Version:** `v1`  
**Client:** Halden Trail

## Summary
Automates daily overdue equipment loan checks using `virtual_now` and flags overdue items in `#it-ops` via teamchat.

## Repository Layout
```
.
├── src/
│   ├── app.py          # Main entrypoint (stdlib only)
│   ├── __init__.py
│   └── mold.json       # Injected by harness (not in repo)
├── pyproject.toml      # PEP 621 metadata
├── Makefile            # check / run targets
├── README.md
├── .gitignore
├── .gitattributes
├── .editorconfig
├── .env.example
└── CHANGELOG.md
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to persist `processed_events`, `pending_approvals`, `completed_actions` across restarts and blue-green swaps. If unset, state is kept in memory for the process lifetime.

## Wire Protocol: `stdio_jsonrpc_v1`
- `stdin`: newline-delimited JSON-RPC requests
- `stdout`: single-line JSON-RPC responses (flushed)
- `stderr`: debug logs

### Methods
- `health` → `{ok: true, version: "v1"}`
- `deliver` with `params: {kind, virtual_now, payload}` → `{status: handled|deferred|rejected, summary: "... (R1) under v1"}`

## Supported `event_kinds`
- `schedule.overdue_check`

## Services (World Tools)
| Tool | Mutating |
|------|----------|
| helpdesk_reply | yes |
| helpdesk_note | yes |
| helpdesk_set_status | yes |
| assets_assign_loan | yes |
| loans_list_active | no |
| teamchat_request_approval | yes |
| teamchat_post | yes |

## Rules
| Rule ID | Title | Description |
|---------|-------|-------------|
| daily_overdue_check | Daily Overdue Loan Flagging | On schedule.overdue_check, call loans_list_active, compute overdue by start_date + loan_window_days vs virtual_now, post each overdue loan to approval_channel via teamchat_post with idempotency_key. |

## Policy Params
- `loan_window_days`: 14
- `hardware_approval_threshold_usd`: 300
- `approval_channel`: `#it-ops`
- `idempotency_key_required`: true
- `virtual_now`: `2026-12-15T11:00:00Z` (default for testing)
