# Halden Trail Equipment Loan Automation

**Product ID:** `prod-halden-trail-909d82ec`
**Version:** `v1`
**Client:** Halden Trail

## Summary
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
└── src/
    ├── __init__.py
    ├── app.py          # Main entrypoint (JSON-RPC stdio server)
    └── mold.json       # Injected by harness (policy config)
```

## Build & Run
```bash
make check   # Syntax check (python3 -m py_compile src/app.py)
make run     # Run server (python3 src/app.py)
```

## Environment Variables
- `RUNTIME_STATE_PATH` (optional): Path to JSON file for persisting `processed_events`, `pending_approvals`, and `completed_actions` across restarts and blue-green swaps. If unset, state is kept in memory only.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: Newline-delimited JSON-RPC requests
- **stdout**: Single-line JSON-RPC responses (flushed after each write)
- **stderr**: Debug/error logs

### Methods
- `health` → `{"ok": true, "version": "v1"}`
- `deliver` with `params: {kind, virtual_now, payload}` → `{"status": "handled"|"deferred"|"rejected", "summary": "..."}`

## Supported Event Kinds
| Kind | Description |
|------|-------------|
| `ticket.created` | New hardware loan request ticket |
| `approval.decided` | Approval decision for pending request |
| `schedule.overdue_check` | Daily scheduled overdue loan scan |

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | Yes | Reply on helpdesk ticket |
| `helpdesk_note` | Yes | Add internal note to ticket |
| `helpdesk_set_status` | Yes | Update ticket status |
| `assets_assign_loan` | Yes | Assign hardware loan to user |
| `loans_list_active` | No | List active equipment loans |
| `teamchat_request_approval` | Yes | Post approval request to teamchat |
| `teamchat_post` | Yes | Post notification to teamchat |

## Rules
| Rule ID | Trigger | Action |
|-------|---------|--------|
| `hw_request_approval_required` | `ticket.created` (hardware) | If amount > $300 → request approval; else assign loan directly |
| `loan_assignment_after_approval` | `approval.decided` (approved) | Assign loan with 14-day due date |
| `daily_overdue_check` | `schedule.overdue_check` | Scan active loans, notify overdue to `#it-ops` |
| `idempotency_on_mutating_calls` | All mutating calls | Require unique `idempotency_key` per call |

## Policy Parameters
| Parameter | Value |
|-----------|-------|
| `standard_loan_duration_days` | 14 |
| `hardware_approval_threshold_usd` | 300 |
| `approval_channel` | `#it-ops` |
| `overdue_check_frequency` | `daily` |
| `overdue_notification_channel` | `#it-ops` |
| `idempotency_required` | `true` |
