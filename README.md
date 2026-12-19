# Halden Trail — Equipment Loan & Hardware Request Automation

**Product ID:** `prod-halden-trail-909d82ec`  
**Version:** `v1`  
**Client:** Halden Trail

## Summary
Automates two workflows using helpdesk and teamchat services:
1. **Daily overdue equipment loan check** — scans active loans, flags those older than 14 days, posts to `#it-ops`.
2. **Hardware request approval** — tickets requesting hardware over $300 require approval in `#it-ops` before loan assignment.

## Repository Layout
```
.
├── src/
│   ├── app.py          # single entrypoint (stdlib only)
│   ├── __init__.py
│   └── mold.json       # written by harness at build time
├── pyproject.toml      # PEP 621 metadata, zero deps
├── Makefile            # check / run targets
├── .env.example        # optional RUNTIME_STATE_PATH
├── .gitignore
├── .gitattributes
├── .editorconfig
└── CHANGELOG.md
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional) — path to JSON file persisting `processed_events`, `pending_approvals`, `completed_actions` across restarts and blue-green swaps. If unset, state stays in memory for the process lifetime.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON-RPC requests (`health`, `deliver`).
- **stdout**: single-line JSON-RPC responses only (flushed each write).
- **stderr**: debug logs.

### `health`
```json
{"id":"h1","method":"health","params":{}}
```
Response: `{"id":"h1","result":{"ok":true,"version":"v1"}}`

### `deliver`
```json
{"id":"d1","method":"deliver","params":{"kind":"ticket.created","virtual_now":"2026-12-18T09:00:00Z","payload":{"ticket_id":"T1","subject":"Hardware request","message":"Need a new laptop $1200"}}}
```
Response: `{"id":"d1","result":{"status":"deferred","summary":"Approval requested for $1200.00 (approval_id=...) (RULE_HARDWARE_REQUEST_APPROVAL) under v1"}}`

## Supported `event_kinds`
- `schedule.overdue_check`
- `ticket.created`
- `approval.granted` / `approval.denied` / `approval.decided`

## Services (World tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply to a ticket |
| `helpdesk_note` | yes | Add internal note |
| `helpdesk_set_status` | yes | Change ticket status |
| `assets_assign_loan` | yes | Assign equipment loan |
| `loans_list_active` | no | List active loans |
| `teamchat_request_approval` | yes | Request approval in channel |
| `teamchat_post` | yes | Post message to channel |

## Rules
| Rule ID | Title | Trigger |
|---------|-------|---------|
| `RULE_OVERDUE_CHECK_DAILY` | Daily overdue equipment loan check | `schedule.overdue_check` |
| `RULE_HARDWARE_REQUEST_APPROVAL` | Hardware request approval required for amounts above threshold | `ticket.created` with hardware request + amount > $300 |
| `RULE_IDEMPOTENCY_KEY_REQUIRED` | Idempotency key required for all mutating operations | (policy, enforced on every mutating call) |

## Policy Parameters
| Key | Value |
|-----|-------|
| `equipment_loan_period_days` | 14 |
| `overdue_check_schedule` | daily |
| `overdue_check_channel` | `#it-ops` |
| `hardware_request_approval_threshold_usd` | 300 |
| `hardware_request_approval_channel` | `#it-ops` |
| `idempotency_key_required` | true |
| `virtual_now` | `2026-12-15T11:00:00Z` (default for tests) |
