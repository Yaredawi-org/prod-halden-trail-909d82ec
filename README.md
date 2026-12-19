# Halden Trail — Policy Engine (prod-halden-trail-909d82ec v1)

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
    ├── app.py          # main entrypoint (stdio JSON-RPC)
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
- **stdin**: newline-delimited JSON requests (`health`, `deliver`).
- **stdout**: single-line JSON responses (flushed after each).
- **stderr**: debug logs only.

### Request Examples
```json
{"id":"h1","method":"health","params":{}}
{"id":"d1","method":"deliver","params":{"kind":"schedule.overdue_check","virtual_now":"2026-12-18T09:00:00Z","payload":{}}}
{"id":"d2","method":"deliver","params":{"kind":"hardware.requested","virtual_now":"2026-12-18T09:00:00Z","payload":{"request_id":"REQ-1","user_id":"U1","asset_id":"A1","amount":450}}}
{"id":"d3","method":"deliver","params":{"kind":"approval.decision","virtual_now":"2026-12-18T09:05:00Z","payload":{"approval_id":"appr-abc","approved":true}}}
```

### Response Format
```json
{"id":"req_id","result":{"status":"handled|deferred|rejected","summary":"... (RULE-XXX) under v1"}}
```

## Supported `event_kinds`
- `schedule.overdue_check` — daily cron trigger for overdue loan detection (RULE-001)
- `hardware.requested` / `hardware.request.created` / `ticket.created` (with hardware context) — hardware provisioning requests (RULE-002)
- `approval.decision` / `approval.decided` / `approval.response` — async approval outcomes (RULE-002)

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply to a ticket |
| `helpdesk_note` | yes | Add internal note |
| `helpdesk_set_status` | yes | Change ticket status |
| `assets_assign_loan` | yes | Assign hardware loan to user |
| `loans_list_active` | no | List all active loans |
| `teamchat_request_approval` | yes | Request approval in channel |
| `teamchat_post` | yes | Post message to channel |

## Rules
| Rule ID | Title | Trigger | Action |
|---------|-------|---------|--------|
| RULE-001 | Daily equipment loan overdue detection | `schedule.overdue_check` | Call `loans_list_active`, compute overdue where loan age > 14 days, post each to `#it-ops` via `teamchat_post` |
| RULE-002 | Hardware request approval gating | Hardware request events | If amount > $300, request approval in `#it-ops` via `teamchat_request_approval`; on approval, call `assets_assign_loan` |

## Policy Parameters
| Param | Value | Used By |
|-------|-------|---------|
| `loan_duration_days` | 14 | RULE-001 |
| `hardware_approval_threshold_usd` | 300 | RULE-002 |
| `approval_channel` | `#it-ops` | RULE-001, RULE-002 |
| `idempotency_key_required` | true | All mutating calls |
