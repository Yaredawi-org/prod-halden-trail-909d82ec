# Halden Trail — Equipment Loan Automation (v1)

**Product ID:** `prod-halden-trail-909d82ec`  
**Version:** `v1`  
**Client:** Halden Trail

## Summary
Automates daily equipment loan overdue checks and enforces hardware request approvals over $300 in `#it-ops`.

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
    ├── app.py          # main entrypoint (stdlib only)
    └── mold.json       # written by harness at build time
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
```json
{"id":"h1","method":"health","params":{}}
```
Response: `{"id":"h1","result":{"ok":true,"version":"v1"}}`

### `deliver`
```json
{"id":"d1","method":"deliver","params":{"kind":"schedule.overdue_check","virtual_now":"2026-12-18T09:00:00Z","payload":{}}}
```
Response: `{"id":"d1","result":{"status":"handled","summary":"Overdue check completed: 2 overdue loans posted to #it-ops (RULE-001) under v1"}}`

## Supported `event_kinds`
- `schedule.overdue_check` — daily overdue loan detection (RULE-001)
- `ticket.created`, `request.created`, `hardware.requested` — hardware request intake (RULE-002)
- `approval.decision`, `approval.decided` — async approval callbacks (RULE-002)

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply to a ticket |
| `helpdesk_note` | yes | Add internal note |
| `helpdesk_set_status` | yes | Change ticket status |
| `assets_assign_loan` | yes | Provision hardware loan |
| `loans_list_active` | no | List active loans |
| `teamchat_request_approval` | yes | Request approval in `#it-ops` |
| `teamchat_post` | yes | Post message to channel |

## Rules
| Rule ID | Title | Trigger | Action |
|---------|-------|---------|--------|
| RULE-001 | Daily equipment loan overdue detection | `schedule.overdue_check` | Call `loans_list_active`, compute overdue where loan age > 14 days, post each to `#it-ops` via `teamchat_post` |
| RULE-002 | Hardware request approval gating | `ticket.created` / `request.created` / `hardware.requested` | If amount > $300, request approval via `teamchat_request_approval` in `#it-ops`; on approval, call `assets_assign_loan` |

## Policy Parameters
| Param | Value | Source |
|-------|-------|--------|
| `loan_duration_days` | 14 | `policy_params` |
| `hardware_approval_threshold_usd` | 300 | `policy_params` |
| `approval_channel` | `#it-ops` | `policy_params` |
| `idempotency_key_required` | true | `policy_params` |
