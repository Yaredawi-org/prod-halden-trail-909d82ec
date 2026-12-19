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
    ├── app.py          # Main entrypoint (policy engine + stdio JSON-RPC server)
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
- **stdin**: Newline-delimited JSON-RPC requests (`{"id": "...", "method": "health|deliver", "params": {...}}`)
- **stdout**: Single-line JSON-RPC responses only (flushed after each write)
- **stderr**: Debug/error logs

### Methods
- `health` → `{"ok": true, "version": "v1"}`
- `deliver` with `params: {kind, virtual_now, payload}` → `{"status": "handled|deferred|rejected", "summary": "... (RULE_ID) under v1"}`

## Supported Event Kinds
| Kind | Description |
|------|-------------|
| `ticket.created` | New hardware/loan request ticket |
| `approval.decided` | Approval decision (approved/rejected) |
| `schedule.overdue_check` | Daily scheduled overdue scan |

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | Yes | Reply on a helpdesk ticket |
| `helpdesk_note` | Yes | Add internal note to ticket |
| `helpdesk_set_status` | Yes | Update ticket status |
| `assets_assign_loan` | Yes | Assign hardware loan after approval |
| `loans_list_active` | No | List active equipment loans |
| `teamchat_request_approval` | Yes | Post approval request to teamchat |
| `teamchat_post` | Yes | Post notification to teamchat |

## Rules
| Rule ID | Trigger | Action |
|---------|---------|--------|
| `hw_approval_gate` | `ticket.created` with amount > $300 | Request approval via `teamchat_request_approval` |
| `loan_assignment_on_approval` | `approval.decided` approved=true | Assign loan via `assets_assign_loan` |
| `daily_overdue_flagging` | `schedule.overdue_check` | Flag overdue loans via `teamchat_post` |

## Policy Parameters
| Parameter | Value | Description |
|-----------|-------|-------------|
| `standard_loan_duration_days` | 14 | Default loan period |
| `hardware_approval_threshold_usd` | 300 | Approval required above this amount |
| `approval_channel` | `#it-ops` | Channel for approval requests |
| `overdue_check_channel` | `#it-ops` | Channel for overdue notifications |
| `overdue_check_frequency` | `daily` | Schedule frequency |
| `idempotency_key_required` | `true` | Enforce idempotency keys |
