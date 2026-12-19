# Halden Trail Policy Engine (prod-halden-trail-909d82ec v1)

Automates daily equipment loan overdue checks and enforces hardware request approvals over $300 in #it-ops.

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
    └── mold.json       # Injected by harness (policy config)
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON file for persisting `processed_events`, `pending_approvals`, `completed_actions` across restarts and blue-green swaps. If unset, state is kept in-memory for the process lifetime.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: Newline-delimited JSON-RPC requests (`{"id":..., "method":..., "params":...}`)
- **stdout**: Single-line JSON-RPC responses only (flush after each). Debug logs go to stderr.

### Methods
- `health` → `{"ok": true, "version": "v1"}`
- `deliver` with `params: { "kind": string, "virtual_now": ISO8601/date, "payload": object }`
  - Returns `{"status": "handled"|"deferred"|"rejected", "summary": string}`
  - World calls via `world.call` request/response on same stdio.

## Supported `event_kinds`
- `schedule.overdue_check` — Daily cron trigger for overdue loan detection (RULE-001)
- `ticket.created`, `request.created`, `hardware.requested`, `asset.requested` — Hardware request intake (RULE-002)
- `approval.decision`, `approval.decided`, `approval.response` — Async approval callbacks

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply to ticket/request |
| `helpdesk_note` | yes | Add internal note |
| `helpdesk_set_status` | yes | Change ticket status |
| `assets_assign_loan` | yes | Provision hardware loan |
| `loans_list_active` | no | List active loans for overdue check |
| `teamchat_request_approval` | yes | Request approval in #it-ops |
| `teamchat_post` | yes | Post notification to channel |

## Rules
| Rule ID | Title | Description |
|---------|-------|-------------|
| RULE-001 | Daily equipment loan overdue detection | On `schedule.overdue_check`, call `loans_list_active`, compute overdue where loan age > 14 days using `virtual_now`, post each to `#it-ops` via `teamchat_post`. |
| RULE-002 | Hardware request approval gating | Before `assets_assign_loan`, if amount > $300, require `teamchat_request_approval` in `#it-ops` with idempotency key; proceed only after approval. |

## Policy Parameters
- `loan_duration_days`: 14
- `hardware_approval_threshold_usd`: 300
- `approval_channel`: "#it-ops"
- `idempotency_key_required`: true
