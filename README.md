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
    ├── app.py          # Main entrypoint (stdlib only)
    └── mold.json       # Injected by harness (not in repo)
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON state file for persistence across restarts and blue-green swaps. If unset, state is kept in-memory only.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON-RPC requests
- **stdout**: single-line JSON-RPC responses (flushed after each write)
- **stderr**: debug logs only

### Methods
- `health` → `{ok: true, version: "v1"}`
- `deliver` with `params: {kind, virtual_now, payload}` → `{status: "handled"|"deferred"|"rejected", summary: "... (R1) under v1"}`

## Supported Event Kinds
| Kind | Description |
|------|-------------|
| `ticket.created` | Hardware loan request via helpdesk ticket |
| `approval.decided` | Approval decision from teamchat |
| `schedule.overdue_check` | Daily scheduled overdue loan scan |

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | Yes | Reply on a helpdesk ticket |
| `helpdesk_note` | Yes | Add internal note to ticket |
| `helpdesk_set_status` | Yes | Update ticket status |
| `assets_assign_loan` | Yes | Assign hardware asset loan to user |
| `loans_list_active` | No | List active equipment loans |
| `teamchat_request_approval` | Yes | Post approval request to teamchat |
| `teamchat_post` | Yes | Post notification to teamchat channel |

## Rules
| Rule ID | Trigger | Action |
|-------|---------|--------|
| `hw_request_approval_required` | `ticket.created` | If amount > $300 → request approval; else assign loan directly |
| `loan_assignment_after_approval` | `approval.decided` (approved) | Assign loan with 14-day due date |
| `daily_overdue_check` | `schedule.overdue_check` | Notify overdue loans to `#it-ops` |
| `idempotency_on_mutating_calls` | All mutating calls | Unique idempotency key required |

## Policy Parameters
| Parameter | Value |
|-----------|-------|
| `standard_loan_duration_days` | 14 |
| `hardware_approval_threshold_usd` | 300 |
| `approval_channel` | `#it-ops` |
| `overdue_check_frequency` | `daily` |
| `overdue_notification_channel` | `#it-ops` |
| `idempotency_required` | `true` |
