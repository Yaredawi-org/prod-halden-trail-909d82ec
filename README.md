# Halden Trail Policy Engine (prod-halden-trail-909d82ec v1)

Automates daily equipment loan overdue checks and enforces hardware request approvals over $300 in #it-ops.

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
    ├── app.py          # Main entrypoint (stdio_jsonrpc_v1)
    └── mold.json       # Written by harness at build time
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON state file for persistence across restarts and blue-green swaps. If unset, state is kept in-memory only.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON-RPC requests (`health`, `deliver`).
- **stdout**: single-line JSON-RPC responses (flushed after each write).
- **stderr**: debug logs only.

### `health`
Request: `{"id":"h1","method":"health","params":{}}`
Response: `{"id":"h1","result":{"ok":true,"version":"v1"}}`

### `deliver`
Request: `{"id":"d1","method":"deliver","params":{"kind":"schedule.overdue_check","virtual_now":"2026-12-18T09:00:00Z","payload":{}}}`
Response: `{"id":"d1","result":{"status":"handled","summary":"Overdue check completed: 2 overdue loans posted to #it-ops (RULE-001) under v1"}}`

## Supported `event_kinds`
- `schedule.overdue_check` — daily overdue loan detection (RULE-001)
- `hardware.requested` / `hardware.request.created` / `ticket.created` / `request.created` — hardware request intake (RULE-002)
- `approval.decided` / `approval.decision` / `approval.response` — approval callbacks (RULE-002)

## Services (World Tools)
| Tool | Mutating | Schema |
|------|----------|--------|
| `helpdesk_reply` | yes | `{ticket_id: string, message: string}` |
| `helpdesk_note` | yes | `{ticket_id: string, note: string}` |
| `helpdesk_set_status` | yes | `{ticket_id: string, status: string}` |
| `assets_assign_loan` | yes | `{asset_id: string, user_id: string}` |
| `loans_list_active` | no | `{}` → `{loans: [{loan_id, start_date, ...}]}` |
| `teamchat_request_approval` | yes | `{channel: string, message: string, amount_usd: number}` → `{approval_id: string}` |
| `teamchat_post` | yes | `{channel: string, message: string}` |

## Rules
| Rule ID | Title | Description |
|---------|-------|-------------|
| RULE-001 | Daily equipment loan overdue detection | On `schedule.overdue_check`, list active loans, compute overdue where loan age > 14 days (from `virtual_now`), post each to `#it-ops` via `teamchat_post`. |
| RULE-002 | Hardware request approval gating | Before `assets_assign_loan`, if amount > $300, require `teamchat_request_approval` in `#it-ops` with idempotency key; execute assignment only after approval. |

## Policy Parameters
- `loan_duration_days`: 14
- `hardware_approval_threshold_usd`: 300
- `approval_channel`: `#it-ops`
- `idempotency_key_required`: true
