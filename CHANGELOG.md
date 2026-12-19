# Changelog

## v1 (2026-01-15)
- Initial implementation compiled from 4 discovery Q&As.
- Implements three rules: hardware approval gate, loan assignment on approval, daily overdue flagging.
- State persistence via `RUNTIME_STATE_PATH` with atomic writes.
- Virtual-time semantics for all date calculations.
- Strict stdio JSON-RPC v1 protocol compliance.
