# Changelog

## v1 (2026-12-18)
- Initial implementation compiled from 4 discovery Q&As.
- RULE-001: Daily equipment loan overdue detection (loan_duration_days=14, posts to #it-ops).
- RULE-002: Hardware request approval gating (threshold=$300, approval in #it-ops).
- State persistence via RUNTIME_STATE_PATH (processed_events, pending_approvals, completed_actions).
- Deterministic idempotency keys, virtual time, stdio JSON-RPC protocol.
