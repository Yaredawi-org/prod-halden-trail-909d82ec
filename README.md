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

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON state file for persistence across restarts and blue-green swaps. If unset, state is kept in-memory only.

## Wire Protocol: `stdio_jsonrpc_v1`
- Read newline-delimited JSON requests from `stdin`.
- Write single-line JSON responses to `stdout` (flushed).
- Debug logs go to `stderr`.

### Methods
- `health` → `{"ok": true, "version": "v1"}`
- `deliver` with params `{kind, virtual_now, payload}` → `{"status": "handled"|"deferred"|"rejected", "summary": "... (rule_id) under v1"}`

## Supported `event_kinds`
- `ticket.created` — equipment loan or hardware request
- `approval.decided` — approval response for high-value hardware
- `schedule.overdue_check` — daily overdue loan flagging

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply to requester |
| `helpdesk_note` | yes | Internal note |
| `helpdesk_set_status` | yes | Set ticket status |
| `assets_assign_loan` | yes | Record loan assignment |
| `loans_list_active` | no | List active loans |
| `teamchat_request_approval` | yes | Request approval in channel |
| `teamchat_post` | yes | Post to channel |

## Rules
| Rule ID | Trigger | Condition | Action |
|---------|---------|-----------|--------|
| `auto_approve_standard_loan` | `ticket.created` | equipment loan, duration ≤ 14 days, amount ≤ $300 | `assets_assign_loan`, `helpdesk_set_status` resolved, `helpdesk_reply` |
| `request_approval_high_value_hardware` | `ticket.created` | hardware request, amount > $300 | `teamchat_request_approval` in #it-ops; on approval → `assets_assign_loan`, `helpdesk_set_status` approved |
| `daily_overdue_loan_flagging` | `schedule.overdue_check` | loan_start_date + 14 days < virtual_now | `teamchat_post` overdue list to #it-ops |

## Policy Parameters
- `standard_loan_max_days`: 14
- `hardware_approval_threshold_usd`: 300
- `approval_channel`: "#it-ops"
- `overdue_check_frequency`: "daily"
- `idempotency_key_required`: true
