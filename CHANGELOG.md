# Changelog

## v1 (2026-01-15)
- Initial implementation compiled from 4 discovery Q&As.
- Implements four rules: hardware request approval routing (R1), hardware request provisioning (R2), daily overdue flagging (R3), refund ticket auto-resolve (R4).
- Stdlib-only Python 3.10, stdio JSON-RPC protocol, deterministic state persistence via `RUNTIME_STATE_PATH`.
