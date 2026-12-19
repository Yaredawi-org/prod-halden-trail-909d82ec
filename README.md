# Halden Trail — Daily Overdue Loan Checker (v1)

**Product ID:** `prod-halden-trail-909d82ec`
**Version:** `v1`
**Client:** Halden Trail

## Summary
Automates daily overdue equipment loan checks using `virtual_now` and flags overdue items in `#it-ops` via teamchat.

## Repository Layout
```
.
├── Makefile
├── README.md
├── CHANGELOG.md
├── .gitignore
├── .gitattributes
├── .editorconfig
├── .env.example
├── pyproject.toml
└── src/
    ├── __init__.py
    ├── app.py          # Main entrypoint (stdlib only)
    └── mold.json       # Injected by harness (not in repo)
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON state file for persisting `processed_events`, `pending_approvals`, `completed_actions` across restarts and blue-green swaps. If unset, state is kept in-memory only.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON-RPC requests (`health`, `deliver`)
- **stdout**: single-line JSON-RPC responses (flushed after each write)
- **stderr**: debug logs

### `health`
```json
{"id":"h1","method":"health","params":{}}
```
Response: `{"id":"h1","result":{"ok":true,"version":"v1"}}`

### `deliver`
```json
{"id":"d1","method":"deliver","params":{"kind":"schedule.overdue_check","virtual_now":"2026-12-18T09:00:00Z","payload":{}}}
```
Response: `{"id":"d1","result":{"status":"handled","summary":"Daily overdue check completed: 2 overdue loan(s) flagged in #it-ops [loans: L1, L2] (v1)"}}`

## Supported `event_kinds`
- `schedule.overdue_check`

## Services (World Tools)
| Tool | Mutating | Schema |
|------|----------|--------|
| `helpdesk_reply` | yes | `{ticket_id: string, message: string}` |
| `helpdesk_note` | yes | `{ticket_id: string, note: string}` |
| `helpdesk_set_status` | yes | `{ticket_id: string, status: string}` |
| `assets_assign_loan` | yes | `{asset_id: string, user_id: string, start_date: string, expected_return_date: string}` |
| `loans_list_active` | no | `{}` |
| `teamchat_request_approval` | yes | `{channel: string, message: string, approval_type: string, amount_usd?: number, metadata?: object}` |
| `teamchat_post` | yes | `{channel: string, message: string}` |

## Rules
| Rule ID | Title | Description |
|---------|-------|-------------|
| `daily_overdue_check` | Daily Overdue Loan Flagging | On `schedule.overdue_check`, call `loans_list_active`, compute overdue by `loan_window_days` (14) vs `virtual_now`, post each overdue loan to `approval_channel` via `teamchat_post` with idempotency key. |

## Policy Parameters
| Param | Value |
|-------|-------|
| `loan_window_days` | 14 |
| `hardware_approval_threshold_usd` | 300 |
| `approval_channel` | `#it-ops` |
| `idempotency_key_required` | true |
| `virtual_now` (default) | `2026-12-15T11:00:00Z` |
