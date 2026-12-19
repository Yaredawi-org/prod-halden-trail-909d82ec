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
- **stdout**: single-line JSON-RPC responses only (flush after each write)
- **stderr**: debug logs

### Methods
- `health` → `{"ok": true, "version": "v1"}`
- `deliver` with `params: { "kind": string, "virtual_now": "YYYY-MM-DD"|"YYYY-MM-DDTHH:MM:SSZ", "payload": object }`

### Supported `event_kinds`
| Kind | Description |
|------|-------------|
| `ticket.created` | New equipment/hardware loan request |
| `approval.decided` | Approval decision for high-value hardware |
| `schedule.overdue_check` | Daily scheduled overdue scan |

### Services (World Tools)
| Tool | Mutating | Schema |
|------|----------|--------|
| `helpdesk_reply` | yes | `{ticket_id, message}` |
| `helpdesk_note` | yes | `{ticket_id, note}` |
| `helpdesk_set_status` | yes | `{ticket_id, status}` |
| `assets_assign_loan` | yes | `{asset_id, user_id, loan_days, amount_usd}` |
| `loans_list_active` | no | `{}` → `{records|items|loans|data: [...]}` |
| `teamchat_request_approval` | yes | `{channel, message, requester, amount_usd}` → `{approval_id}` |
| `teamchat_post` | yes | `{channel, message}` |

### Rules
| Rule ID | Trigger | Condition | Action |
|---------|---------|-----------|--------|
| `auto_approve_standard_loan` | `ticket.created` | loan_type in {standard,equipment} ∧ duration ≤ 14 ∧ amount ≤ $300 | `assets_assign_loan` + `helpdesk_set_status(resolved)` + `helpdesk_reply` |
| `request_approval_high_value_hardware` | `ticket.created` | loan_type=hardware ∧ amount > $300 | `teamchat_request_approval` in `#it-ops`; on approval → `assets_assign_loan` + `helpdesk_set_status(approved)` |
| `daily_overdue_loan_flagging` | `schedule.overdue_check` | loan_start_date + 14 < virtual_now | `teamchat_post` to `#it-ops` with overdue list |

### Policy Parameters
| Param | Value |
|-------|-------|
| `standard_loan_max_days` | 14 |
| `hardware_approval_threshold_usd` | 300 |
| `approval_channel` | `#it-ops` |
| `overdue_check_frequency` | `daily` |
| `idempotency_key_required` | `true` |
