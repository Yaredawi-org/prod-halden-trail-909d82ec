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
    ├── app.py          # main entrypoint (stdio JSON-RPC)
    └── mold.json       # written by harness at build time
```

## Build & run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): path to JSON state file for `processed_events`, `pending_approvals`, `completed_actions`. If unset, state is kept in-memory only (lost on restart).

## Wire protocol: `stdio_jsonrpc_v1`
- `stdin`: newline-delimited JSON requests (`health`, `deliver`).
- `stdout`: single-line JSON responses (flushed).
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
Response: `{"id":"d1","result":{"status":"handled","summary":"Posted 2 overdue loan(s) to #it-ops (RULE-001) under v1"}}`

## Supported `event_kinds`
- `schedule.overdue_check` — daily overdue loan scan (RULE-001)
- `ticket.created`, `request.created`, `hardware.request.created` — hardware request intake (RULE-002)
- `approval.decision`, `approval.decided`, `teamchat.approval.decision` — approval callbacks (RULE-002)

## Services (World tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply to a ticket |
| `helpdesk_note` | yes | Add internal note |
| `helpdesk_set_status` | yes | Change ticket status |
| `assets_assign_loan` | yes | Provision hardware loan |
| `loans_list_active` | no | List active loans |
| `teamchat_request_approval` | yes | Request approval in #it-ops |
| `teamchat_post` | yes | Post message to channel |

## Rules
| Rule ID | Title | Trigger | Action |
|---------|-------|---------|--------|
| RULE-001 | Daily equipment loan overdue detection | `schedule.overdue_check` | List active loans, compute age > 14 days, post each to #it-ops |
| RULE-002 | Hardware request approval gating | Hardware request events | If amount > $300, request approval; else assign loan directly |

## Policy params
- `loan_duration_days`: 14
- `hardware_approval_threshold_usd`: 300
- `approval_channel`: #it-ops
- `idempotency_key_required`: true
