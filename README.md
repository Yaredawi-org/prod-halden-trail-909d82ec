# Halden Trail Policy Engine

**Product ID:** `prod-halden-trail-909d82ec`  
**Version:** `v1`  
**Client:** Halden Trail

## Summary
Automates daily equipment loan overdue checks and enforces hardware request approvals over $300 in `#it-ops`.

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
    └── mold.json       # Injected by harness (config + policy)
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON state file for persistence across restarts and blue-green swaps. If unset, state is kept in-memory only.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON-RPC requests (`health`, `deliver`)
- **stdout**: single-line JSON-RPC responses (flushed after each write)
- **stderr**: debug logs only

### `health`
```json
{"id": "h1", "method": "health", "params": {}}
```
Response: `{"id": "h1", "result": {"ok": true, "version": "v1"}}`

### `deliver`
```json
{"id": "d1", "method": "deliver", "params": {"kind": "schedule.overdue_check", "virtual_now": "2026-12-18T09:00:00Z", "payload": {}}}
```
Response: `{"id": "d1", "result": {"status": "handled", "summary": "Posted 1 overdue loan(s) to #it-ops under v1"}}`

## Supported `event_kinds`
- `schedule.overdue_check` — daily overdue loan scan (RULE-001)
- `hardware.requested` / `hardware.request` / `ticket.created` / `request.created` — hardware provisioning requests (RULE-002)
- `approval.decision` / `approval.decided` / `approval.response` — approval outcomes

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply to a ticket |
| `helpdesk_note` | yes | Add internal note |
| `helpdesk_set_status` | yes | Change ticket status |
| `assets_assign_loan` | yes | Assign asset loan to user |
| `loans_list_active` | no | List active loans |
| `teamchat_request_approval` | yes | Request approval in channel |
| `teamchat_post` | yes | Post message to channel |

## Rules
| Rule ID | Title | Description |
|---------|-------|-------------|
| `RULE-001` | Daily equipment loan overdue detection | On `schedule.overdue_check`, call `loans_list_active`, compute overdue where loan age > 14 days using `virtual_now`, post each to `#it-ops` via `teamchat_post`. |
| `RULE-002` | Hardware request approval gating | Before `assets_assign_loan`, if amount > $300, require `teamchat_request_approval` in `#it-ops` with idempotency key; proceed only after approval. |

## Policy Parameters
| Parameter | Value | Description |
|-----------|-------|-------------|
| `loan_duration_days` | 14 | Max loan age before overdue |
| `hardware_approval_threshold_usd` | 300 | Approval required above this amount |
| `approval_channel` | `#it-ops` | Channel for approval requests and overdue posts |
| `idempotency_key_required` | true | All mutating calls must include idempotency key |
