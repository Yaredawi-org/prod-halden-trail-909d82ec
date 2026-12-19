# Changelog

## v1 (2026-01-15)
- Initial implementation compiled from 4 discovery Q&As.
- Implements hardware request approval threshold (R1), loan assignment after approval (R2), daily overdue check (R3), and idempotency on mutating calls (R4).
- State persistence via `RUNTIME_STATE_PATH` with atomic writes.
- Virtual time handling for all date calculations.
- Strict `stdio_jsonrpc_v1` protocol compliance.
