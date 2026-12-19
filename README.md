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
    ├── app.py          # Main entrypoint (policy engine + stdio JSON-RPC server)
    └── mold.json       # Injected by harness (version, services, rules, policy_params, event_kinds)
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON file for persisting `processed_events`, `pending_approvals`, `completed_actions` across restarts and blue-green swaps. If unset, state is kept in-memory for the process lifetime.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON-RPC requests (`{"id":..., "method":..., "params":...}`)
- **stdout**: single-line JSON-RPC responses/results (flushed after each write)
- **stderr**: debug logs only

### Methods
- `health` → `{"ok": true, "version": "v1"}`
- `deliver` with `params: { "kind": string, "virtual_now": "YYYY-MM-DDTHH:MM:SSZ", "payload": object }`

### Supported `event_kinds`
- `schedule.overdue_check` — daily scheduled job (RULE-001)
- `ticket.created`, `request.created`, `hardware.requested` — hardware requests (RULE-002)
- `approval.decision`, `approval.decided` — async approval responses

### Services (World Tools)
| Tool | Mutating | Schema |
|------|----------|--------|
| `helpdesk_reply` | yes | `{ticket_id: string, message: string}` |
| `helpdesk_note` | yes | `{ticket_id: string, message: string}` |
| `helpdesk_set_status` | yes | `{ticket_id: string, status: string}` |
| `assets_assign_loan` | yes | `{asset_id: string, user_id: string, due_date: string}` |
| `loans_list_active` | no | `{}` → `{loans: [...]}` |
| `teamchat_request_approval` | yes | `{channel: string, message: string, amount_usd: number}` → `{approval_id: string}` |
| `teamchat_post` | yes | `{channel: string, message: string}` |

### Rules
| Rule ID | Title | Description |
|---------|-------|-------------|
| `RULE-001` | Daily equipment loan overdue detection | On `schedule.overdue_check`, list active loans, compute age > `loan_duration_days` (14) using `virtual_now`, post each overdue loan to `approval_channel` via `teamchat_post`. |
| `RULE-002` | Hardware request approval gating | Before `assets_assign_loan`, if request amount > `hardware_approval_threshold_usd` (300), require `teamchat_request_approval` in `approval_channel` with idempotency key; proceed only after approval. |

### Policy Parameters
- `loan_duration_days`: 14
- `hardware_approval_threshold_usd`: 300
- `approval_channel`: `#it-ops`
- `idempotency_key_required`: true
