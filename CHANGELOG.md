# Changelog

## v1 (2026-12-18)
- Initial implementation compiled from 4 discovery Q&As.
- RULE-001: Daily equipment loan overdue detection (schedule.overdue_check → loans_list_active → teamchat_post to #it-ops).
- RULE-002: Hardware request approval gating over $300 (hardware.requested → teamchat_request_approval → assets_assign_loan on approval).
- State persistence via RUNTIME_STATE_PATH (processed_events, pending_approvals, completed_actions).
- stdio_jsonrpc_v1 wire protocol with health and deliver methods.
