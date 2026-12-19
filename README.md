# Halden Trail Policy Engine

**Product ID:** `prod-halden-trail-909d82ec`  
**Version:** `v1`  
**Client:** Halden Trail

## Summary
Automates hardware request approval routing, loan provisioning, daily overdue flagging, and routine refund ticket resolution per policy thresholds using helpdesk, asset loan, and teamchat services.

## Repository Layout
```
.
├── src/
│   ├── app.py          # Main entrypoint (policy engine + stdio JSON-RPC server)
│   └── __init__.py     # Empty package marker
├── pyproject.toml      # PEP 621 project metadata (no dependencies)
├── README.md           # This file
├── .gitignore
├── .gitattributes
├── .editorconfig
├── .env.example
├── CHANGELOG.md
└── Makefile
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON file for persisting `processed_events`, `pending_approvals`, and `completed_actions` across restarts and blue-green swaps. If unset, state is kept in memory for the process lifetime.

## Wire Protocol: `stdio_jsonrpc_v1`
The process reads newline-delimited JSON-RPC requests from `stdin` and writes single-line JSON responses to `stdout` (flushed after each write). Debug logs go to `stderr`.

### Methods
- `health` → `{ "ok": true, "version": "v1" }`
- `deliver` with `params: { "kind": string, "virtual_now": string (ISO-8601 date or timestamp), "payload": object }`

### Supported `event_kinds`
| Kind | Description |
|------|-------------|
| `ticket.created` | New helpdesk ticket (hardware request or refund) |
| `approval.decided` | Approval decision from teamchat |
| `schedule.overdue_check` | Daily scheduled overdue loan scan |

### Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Send reply on a ticket |
| `helpdesk_note` | yes | Add internal note to a ticket |
| `helpdesk_set_status` | yes | Update ticket status |
| `assets_assign_loan` | yes | Assign hardware loan after approval |
| `loans_list_active` | no | List active equipment loans |
| `teamchat_request_approval` | yes | Post approval request to channel |
| `teamchat_post` | yes | Post notification to channel |

### Rules
| Rule ID | Title | Trigger | Action |
|---------|-------|---------|--------|
| `hw_request_approval_routing` | Route hardware requests above threshold for approval | `ticket.created` (hardware, amount > $300) | `teamchat_request_approval` + `helpdesk_note` |
| `hw_request_provisioning` | Provision approved hardware request as loan | `approval.decided` (approved) | `assets_assign_loan` + `helpdesk_set_status` + `helpdesk_reply` |
| `daily_overdue_flagging` | Flag overdue loans daily | `schedule.overdue_check` | `loans_list_active` → `teamchat_post` + `helpdesk_note` |
| `refund_ticket_auto_resolve` | Auto-resolve routine refund tickets | `ticket.created` (refund) | `loans_list_active` → `helpdesk_set_status`/`helpdesk_reply` or `teamchat_request_approval` |

### Policy Parameters
| Parameter | Value |
|-----------|-------|
| `standard_loan_duration_days` | 14 |
| `hardware_request_approval_threshold_usd` | 300 |
| `approval_channel` | `#it-ops` |
| `overdue_check_channel` | `#it-ops` |
| `idempotency_key_required` | true |
