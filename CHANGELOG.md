# Changelog

## v1 (2026-12-18)
- Initial implementation compiled from 4 discovery Q&As.
- RULE-001: Daily overdue loan detection with `loans_list_active` + `teamchat_post` to `#it-ops`.
- RULE-002: Hardware request approval gating over $300 via `teamchat_request_approval` + `assets_assign_loan`.
- State persistence via `RUNTIME_STATE_PATH` (processed events, pending approvals, completed actions).
- stdio JSON-RPC v1 wire protocol with `world.call` for external tools.
