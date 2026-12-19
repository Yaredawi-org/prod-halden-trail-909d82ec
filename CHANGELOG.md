# Changelog

## v1 (2026-12-18)
- Initial implementation compiled from 4 discovery Q&As.
- Implements RULE-001: daily equipment loan overdue detection via `schedule.overdue_check`.
- Implements RULE-002: hardware request approval gating over $300 in #it-ops.
- State persistence via optional `RUNTIME_STATE_PATH`.
- stdio_jsonrpc_v1 protocol with `health` and `deliver` methods.
