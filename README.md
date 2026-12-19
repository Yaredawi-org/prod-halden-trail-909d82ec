# prod-halden-trail-909d82ec v1

Client: Local IT Ops

Summary: Handle IT hardware purchase requests (requiring #it-ops approval strictly above $300) and 14-day equipment loans with daily schedule.overdue_check alerts in #it-ops, passing a unique idempotency_key on every mutating call.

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
    ├── app.py
    └── mold.json   # written by harness
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON file for persisting `processed_events`, `pending_approvals`, `completed_actions` across restarts and blue-green swaps. If unset, state is kept in-memory for the process lifetime.

## Wire Protocol: `stdio_jsonrpc_v1`
- `stdin`: newline-delimited JSON-RPC requests
- `stdout`: single-line JSON-RPC responses (flushed)
- `stderr`: debug logs

### Methods
- `health` → `{ok: true, version: "v1"}`
- `deliver` with `params: {kind, virtual_now, payload}` → `{status: "handled"|"deferred"|"rejected", summary: "... (R1) under v1"}`

## Supported `event_kinds`
- `ticket.created` — hardware purchase or equipment loan request
- `approval.decided` — human approval decision for pending requests
- `schedule.overdue_check` — daily cron to flag overdue loans

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply to ticket with policy signature |
| `helpdesk_note` | yes | Internal note on ticket |
| `helpdesk_set_status` | yes | Set ticket status |
| `assets_assign_loan` | yes | Assign 14-day equipment loan |
| `loans_list_active` | no | List active loans (read-only) |
| `teamchat_request_approval` | yes | Request approval in #it-ops |
| `teamchat_post` | yes | Post alert to #it-ops |

## Rules
| Rule | Description |
|------|-------------|
| R1 | Hardware purchase > $300 requires approval via `teamchat_request_approval`; ≤ $300 auto-approved |
| R2 | Equipment loans last 14 days; `schedule.overdue_check` flags overdue loans via `teamchat_post` |
| R3 | Every mutating call gets unique deterministic `idempotency_key` (includes tool name); read calls get `null` |

## Policy Parameters
- `approval_limit_usd`: 300.0
- `window_days`: 14
- `approval_channel`: "#it-ops"
- `reply_signature`: "IT Ops Support"
- `test_mode_only`: true
- `idempotency_required`: true
