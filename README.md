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
│   ├── app.py          # Main entrypoint (JSON-RPC over stdio)
│   ├── __init__.py     # Empty package marker
│   └── mold.json       # Injected by harness (policy, services, rules)
├── pyproject.toml      # PEP 621 metadata (no dependencies)
├── Makefile            # check / run targets
├── README.md           # This file
├── .gitignore
├── .gitattributes
├── .editorconfig
├── .env.example
└── CHANGELOG.md
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON state file for persistence across restarts and blue-green swaps. If unset, state is kept in memory only.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON-RPC requests
- **stdout**: single-line JSON-RPC responses (flushed after each write)
- **stderr**: debug logs only

### Methods
- `health` → `{ok: true, version: "v1"}`
- `deliver` with `params: {kind, virtual_now, payload}` → `{status: "handled"|"deferred"|"rejected", summary: "... (R1) under v1"}`

## Supported `event_kinds`
- `ticket.created` — hardware requests, refund requests
- `approval.decided` — approval outcomes for hardware/refund exceptions
- `schedule.overdue_check` — daily overdue loan scan

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply on a ticket |
| `helpdesk_note` | yes | Internal note on a ticket |
| `helpdesk_set_status` | yes | Update ticket status |
| `assets_assign_loan` | yes | Provision hardware loan |
| `loans_list_active` | no | List active loans |
| `teamchat_request_approval` | yes | Request approval in teamchat |
| `teamchat_post` | yes | Post notification to teamchat |

## Rules
| Rule ID | Title | Trigger |
|-------|-------|---------|
| `hw_request_approval_routing` | Route hardware requests above threshold for approval | `ticket.created` + amount > $300 |
| `hw_request_provisioning` | Provision approved hardware request as loan | `approval.decided` (approved) or `ticket.created` (≤$300) |
| `daily_overdue_flagging` | Flag overdue loans daily | `schedule.overdue_check` |
| `refund_ticket_auto_resolve` | Auto-resolve routine refund tickets | `ticket.created` (refund) |

## Policy Parameters
- `standard_loan_duration_days`: 14
- `hardware_request_approval_threshold_usd`: 300
- `approval_channel`: `#it-ops`
- `overdue_check_channel`: `#it-ops`
- `idempotency_key_required`: true
