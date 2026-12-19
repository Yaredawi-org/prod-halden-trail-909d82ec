# Halden Trail Equipment Loan Management (prod-halden-trail-909d82ec v1)

Automated equipment loan management with approval workflows and daily overdue detection.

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
    ├── app.py          # Main entrypoint (stdio JSON-RPC server)
    └── mold.json       # Injected by harness (policy, services, rules)
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON state file for persistence across restarts and blue-green swaps. If unset, state is kept in-memory only.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: Newline-delimited JSON-RPC requests (`{"id": "...", "method": "health|deliver", "params": {...}}`)
- **stdout**: Single-line JSON-RPC responses only (flush after each write)
- **stderr**: Debug logs

### Methods
- `health` → `{"ok": true, "version": "v1"}`
- `deliver` with `params: { "kind": "ticket.created|approval.decided|schedule.overdue_check", "virtual_now": "ISO-8601 UTC", "payload": {...} }`
  - Returns `{"status": "handled|deferred|rejected", "summary": "... (RULE_ID) under v1"}`
  - On approval-required: calls `teamchat_request_approval`, stores pending action, returns `deferred`
  - On approval decision: executes stored `assets_assign_loan` if approved, returns `handled`
  - On schedule: calls `loans_list_active`, posts overdue notices via `teamchat_post`

## Event Kinds
- `ticket.created` — Hardware loan request (may trigger approval if amount > $300)
- `approval.decided` — Approval decision for pending hardware request
- `schedule.overdue_check` — Daily cron to flag overdue loans

## Services (World Tools)
| Tool | Purpose | Mutating |
|------|---------|----------|
| `helpdesk_reply` | Send reply on ticket | Yes |
| `helpdesk_note` | Add internal note | Yes |
| `helpdesk_set_status` | Update ticket status | Yes |
| `assets_assign_loan` | Assign hardware loan | Yes |
| `loans_list_active` | List active loans | No |
| `teamchat_request_approval` | Post approval request | Yes |
| `teamchat_post` | Post notification | Yes |

## Rules
| Rule ID | Trigger | Action |
|---------|---------|--------|
| `hw_approval_gate` | `ticket.created` with amount > $300 | Request approval via `teamchat_request_approval` |
| `loan_assignment_on_approval` | `approval.decided` approved=true | Assign loan via `assets_assign_loan` |
| `daily_overdue_flagging` | `schedule.overdue_check` | Flag overdue loans via `teamchat_post` |

## Policy Parameters
- `standard_loan_duration_days`: 14
- `hardware_approval_threshold_usd`: 300
- `approval_channel`: `#it-ops`
- `overdue_check_channel`: `#it-ops`
- `overdue_check_frequency`: `daily`
- `idempotency_key_required`: true
