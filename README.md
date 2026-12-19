# Halden Trail — Equipment Loan & Hardware Request Automation

**Product ID:** `prod-halden-trail-909d82ec`  
**Version:** `v1`  
**Client:** Halden Trail

## Summary
Automates equipment loan overdue detection and hardware request approval workflows using helpdesk and teamchat services. Implements two core rules:
- **RULE_OVERDUE_CHECK_DAILY**: Daily scheduled check of active loans; posts overdue alerts to `#it-ops`.
- **RULE_HARDWARE_REQUEST_APPROVAL**: Hardware requests above $300 require approval via teamchat before loan assignment.

## Repository Layout
```
.
├── src/
│   ├── app.py          # Main entrypoint (stdio JSON-RPC server)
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
- **stdin**: Newline-delimited JSON-RPC requests (`health`, `deliver`).
- **stdout**: Single-line JSON-RPC responses/results (flushed after each write).
- **stderr**: Debug logs only.

### `health`
```json
{"id":"h1","method":"health","params":{}}
```
Response: `{"id":"h1","result":{"ok":true,"version":"v1"}}`

### `deliver`
```json
{"id":"d1","method":"deliver","params":{"kind":"schedule.overdue_check","virtual_now":"2026-12-18T09:00:00Z","payload":{}}}
```
Response: `{"id":"d1","result":{"status":"handled","summary":"Posted overdue alert for 3 loans to #it-ops (RULE_OVERDUE_CHECK_DAILY) under v1"}}`

## Supported `event_kinds`
- `schedule.overdue_check` — Daily overdue loan scan
- `ticket.created`, `ticket.updated` — Helpdesk ticket events (hardware requests)
- `request.created`, `request.submitted` — Generic request events
- `approval.granted`, `approval.denied`, `approval.decided` — Approval decisions

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | Yes | Reply to a ticket |
| `helpdesk_note` | Yes | Add internal note to ticket |
| `helpdesk_set_status` | Yes | Change ticket status |
| `assets_assign_loan` | Yes | Assign equipment loan to user |
| `loans_list_active` | No | List all active loans |
| `teamchat_request_approval` | Yes | Request approval in channel |
| `teamchat_post` | Yes | Post message to channel |

## Rules
| Rule ID | Title | Trigger | Action |
|---------|-------|---------|--------|
| `RULE_OVERDUE_CHECK_DAILY` | Daily overdue equipment loan check | `schedule.overdue_check` | List active loans, flag overdue (>14 days), post to `#it-ops` |
| `RULE_HARDWARE_REQUEST_APPROVAL` | Hardware request approval required for amounts above threshold | Hardware ticket with amount > $300 | Request approval in `#it-ops`, assign loan after approval |
| `RULE_IDEMPOTENCY_KEY_REQUIRED` | Idempotency key required for all mutating operations | All mutating calls | Include deterministic `idempotency_key` |

## Policy Parameters
| Parameter | Value | Description |
|-----------|-------|-------------|
| `equipment_loan_period_days` | 14 | Loan period before overdue |
| `overdue_check_schedule` | daily | Schedule for overdue check |
| `overdue_check_channel` | `#it-ops` | Channel for overdue alerts |
| `hardware_request_approval_threshold_usd` | 300 | Approval threshold in USD |
| `hardware_request_approval_channel` | `#it-ops` | Channel for approval requests |
| `idempotency_key_required` | true | Enforce idempotency keys |
| `virtual_now` | `2026-12-15T11:00:00Z` | Reference timestamp for testing |
