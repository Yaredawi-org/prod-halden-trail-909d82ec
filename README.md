# Halden Trail — prod-halden-trail-909d82ec v1

Automates daily equipment loan overdue checks and enforces hardware request approvals over $300 in #it-ops.

## Repository layout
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
    ├── app.py          # main entrypoint (stdlib only)
    └── mold.json       # written by harness at build time
```

## Build & run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): path to JSON file for persisting `processed_events`, `pending_approvals`, `completed_actions` across restarts and blue-green swaps. If unset, state is kept in-memory only.

## Wire protocol: `stdio_jsonrpc_v1`
- `stdin`: newline-delimited JSON-RPC requests (`health`, `deliver`).
- `stdout`: single-line JSON-RPC responses (flushed after each write).
- `stderr`: debug logs only.

### `health`
```json
{"id":"h1","method":"health","params":{}}
```
Response: `{"id":"h1","result":{"ok":true,"version":"v1"}}`

### `deliver`
```json
{"id":"d1","method":"deliver","params":{"kind":"schedule.overdue_check","virtual_now":"2026-12-18T09:00:00Z","payload":{}}}
```
Response: `{"id":"d1","result":{"status":"handled","summary":"Posted 1 overdue loan(s) to #it-ops (RULE-001) under v1"}}`

## Supported `event_kinds`
- `schedule.overdue_check` — daily overdue loan detection
- `hardware.requested` — hardware provisioning request (subject/body with amount)
- `ticket.created` / `request.created` — generic request entry points
- `approval.decided` / `approval.decision` — approval callbacks

## Services (World tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply to a ticket |
| `helpdesk_note` | yes | Add internal note |
| `helpdesk_set_status` | yes | Change ticket status |
| `assets_assign_loan` | yes | Provision hardware to user |
| `loans_list_active` | no | List active equipment loans |
| `teamchat_request_approval` | yes | Request approval in #it-ops |
| `teamchat_post` | yes | Post message to channel |

## Rules
| Rule ID | Title | Trigger | Action |
|---------|-------|---------|--------|
| RULE-001 | Daily equipment loan overdue detection | `schedule.overdue_check` | Call `loans_list_active`, compute overdue where loan age > 14 days, post each to `#it-ops` via `teamchat_post` |
| RULE-002 | Hardware request approval gating | `hardware.requested` / `ticket.created` with amount > $300 | Request approval via `teamchat_request_approval` in `#it-ops`; on approval, call `assets_assign_loan` |

## Policy parameters
- `loan_duration_days`: 14
- `hardware_approval_threshold_usd`: 300
- `approval_channel`: `#it-ops`
- `idempotency_key_required`: true
