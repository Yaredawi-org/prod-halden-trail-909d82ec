# Halden Trail Equipment Loan Automation (prod-halden-trail-909d82ec v1)

Automates equipment loan processing with policy-based auto-approval for standard loans within 14 days and $300 threshold, routes hardware requests above $300 for approval in #it-ops, and runs daily overdue checks using virtual_now.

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

## Configuration
- `RUNTIME_STATE_PATH` (optional): Path to JSON file for persisting `processed_events`, `pending_approvals`, `completed_actions` across restarts and blue-green swaps. If unset, state is kept in memory for the process lifetime.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON requests (`health`, `deliver`).
- **stdout**: single-line JSON responses (flushed after each write).
- **stderr**: debug logs only.

### Requests
- `health`: `{"id":"req-1","method":"health","params":{}}`
- `deliver`: `{"id":"d1","method":"deliver","params":{"kind":"ticket.created|approval.decided|schedule.overdue_check","virtual_now":"2026-12-18T09:00:00Z","payload":{...}}}`

### Responses
- `health`: `{"id":"req-1","result":{"ok":true,"version":"v1"}}`
- `deliver`: `{"id":"d1","result":{"status":"handled|deferred|rejected","summary":"... (R1) under v1"}}`

## Supported `event_kinds`
- `ticket.created` — equipment loan or hardware request
- `approval.decided` — approval decision for pending high-value hardware
- `schedule.overdue_check` — daily overdue loan scan

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply to requester on ticket |
| `helpdesk_note` | yes | Add internal note to ticket |
| `helpdesk_set_status` | yes | Set ticket status (resolved/approved/rejected) |
| `assets_assign_loan` | yes | Assign equipment loan record |
| `loans_list_active` | no | List active loans for overdue check |
| `teamchat_request_approval` | yes | Request approval in #it-ops |
| `teamchat_post` | yes | Post message to channel |

## Rules
| Rule ID | Title | Trigger | Condition | Action |
|---------|-------|---------|-----------|--------|
| `auto_approve_standard_loan` | Auto-approve standard equipment loans within policy | `ticket.created` (equipment loan) | `loan_duration_days <= 14` AND `loan_amount_usd <= 300` | `assets_assign_loan` + `helpdesk_set_status(resolved)` + `helpdesk_reply` |
| `request_approval_high_value_hardware` | Request approval for hardware requests exceeding threshold | `ticket.created` (hardware request) | `loan_amount_usd > 300` | `teamchat_request_approval` in `#it-ops`; on approval → `assets_assign_loan` + `helpdesk_set_status(approved)` |
| `daily_overdue_loan_flagging` | Flag overdue loans daily in operations channel | `schedule.overdue_check` | `loan_start_date + 14 < virtual_now` | `teamchat_post` to `#it-ops` with overdue list |

## Policy Parameters
- `standard_loan_max_days`: 14
- `hardware_approval_threshold_usd`: 300
- `approval_channel`: `#it-ops`
- `overdue_check_frequency`: `daily`
- `idempotency_key_required`: true
