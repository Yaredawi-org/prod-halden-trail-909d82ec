# Halden Trail Policy Engine (prod-halden-trail-909d82ec v1)

Automates hardware request approval routing, loan provisioning, daily overdue flagging, and routine refund ticket resolution per policy thresholds using helpdesk, asset loan, and teamchat services.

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
└── src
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
- `RUNTIME_STATE_PATH` (optional): Path to JSON file for persisting `processed_events`, `pending_approvals`, `completed_actions` across restarts and blue-green swaps. If unset, state is kept in memory for the process lifetime.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON-RPC requests (`health`, `deliver`).
- **stdout**: single-line JSON-RPC responses only (flushed after each write).
- **stderr**: debug logs.

### `health`
```json
{"id":"h1","method":"health","params":{}}
```
Response: `{"id":"h1","result":{"ok":true,"version":"v1"}}`

### `deliver`
```json
{"id":"d1","method":"deliver","params":{"kind":"ticket.created","virtual_now":"2026-12-18T09:00:00Z","payload":{"ticket_id":"T1","subject":"Hardware request","message":"Need laptop $500"}}}
```
Response: `{"id":"d1","result":{"status":"deferred","summary":"Approval requested for T1 ($500.00) via APP-1 (R1) under v1"}}`

## Supported `event_kinds`
- `ticket.created` — new helpdesk ticket (hardware request or refund)
- `approval.decided` — approval decision from teamchat
- `schedule.overdue_check` — daily scheduled overdue loan scan

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Send reply on ticket |
| `helpdesk_note` | yes | Add internal note |
| `helpdesk_set_status` | yes | Update ticket status |
| `assets_assign_loan` | yes | Provision hardware loan |
| `loans_list_active` | no | List active loans |
| `teamchat_request_approval` | yes | Request approval in channel |
| `teamchat_post` | yes | Post notification to channel |

## Rules
| Rule ID | Title | Trigger | Action |
|---------|-------|---------|--------|
| `hw_request_approval_routing` | Route hardware requests above threshold for approval | `ticket.created` + hardware + amount > $300 | `teamchat_request_approval` + `helpdesk_note` |
| `hw_request_provisioning` | Provision approved hardware request as loan | `approval.decided` + approved | `assets_assign_loan` + `helpdesk_set_status` + `helpdesk_reply` |
| `daily_overdue_flagging` | Flag overdue loans daily | `schedule.overdue_check` | `loans_list_active` → `teamchat_post` + `helpdesk_note` |
| `refund_ticket_auto_resolve` | Auto-resolve routine refund tickets | `ticket.created` + refund | `loans_list_active` → `helpdesk_set_status`/`helpdesk_reply` OR `teamchat_request_approval` |

## Policy Parameters
- `standard_loan_duration_days`: 14
- `hardware_request_approval_threshold_usd`: 300
- `approval_channel`: `#it-ops`
- `overdue_check_channel`: `#it-ops`
- `idempotency_key_required`: true
