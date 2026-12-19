# Halden Trail Equipment Loan Automation (prod-halden-trail-909d82ec v1)

Automates equipment loan processing with policy-driven approval thresholds, 14-day standard loan duration, daily overdue checks, and teamchat notifications for IT operations.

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
    ├── app.py
    └── mold.json (written by harness)
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to persist `processed_events`, `pending_approvals`, `completed_actions` across restarts and blue-green swaps. If unset, state is kept in-memory for the process lifetime.

## Wire Protocol: `stdio_jsonrpc_v1`
- `stdin`: newline-delimited JSON-RPC requests (`health`, `deliver`).
- `stdout`: single-line JSON-RPC responses (flushed after each write).
- `stderr`: debug/error logs only.

### `health`
Request: `{"id":"h1","method":"health","params":{}}`
Response: `{"id":"h1","result":{"ok":true,"version":"v1"}}`

### `deliver`
Request: `{"id":"d1","method":"deliver","params":{"kind":"ticket.created|approval.decided|schedule.overdue_check","virtual_now":"2026-12-18T09:00:00Z","payload":{...}}}`
Response: `{"id":"d1","result":{"status":"handled|deferred|rejected","summary":"... (R1) under v1"}}`

## Supported `event_kinds`
- `ticket.created` — hardware loan request
- `approval.decided` — approval decision for pending request
- `schedule.overdue_check` — daily scheduled overdue scan

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply on a helpdesk ticket |
| `helpdesk_note` | yes | Add internal note to ticket |
| `helpdesk_set_status` | yes | Update ticket status |
| `assets_assign_loan` | yes | Assign hardware asset loan to user |
| `loans_list_active` | no | List active equipment loans |
| `teamchat_request_approval` | yes | Post approval request to teamchat |
| `teamchat_post` | yes | Post notification to teamchat |

## Rules
| Rule ID | Title | Trigger | Action |
|---------|-------|---------|--------|
| `hw_request_approval_required` | Hardware request approval threshold | `ticket.created` | If `amount_usd > 300` → request approval; else assign loan directly |
| `loan_assignment_after_approval` | Assign loan after approval | `approval.decided` (approved) | Assign loan with stored asset/user/due_date |
| `daily_overdue_check` | Daily overdue loan notification | `schedule.overdue_check` | List active loans, notify overdue ones |
| `idempotency_on_mutating_calls` | Idempotency key required | All mutating calls | Unique `idempotency_key` per call |

## Policy Parameters
- `standard_loan_duration_days`: 14
- `hardware_approval_threshold_usd`: 300
- `approval_channel`: `#it-ops`
- `overdue_check_frequency`: `daily`
- `overdue_notification_channel`: `#it-ops`
- `idempotency_required`: true
