# Changelog

## v1 (2026-12-18)
- Initial implementation compiled from 4 discovery Q&As.
- Implements hardware request approval threshold ($300), 14-day loan duration, daily overdue checks, and idempotency on all mutating calls.
- State persistence via RUNTIME_STATE_PATH with atomic writes.
- Virtual time handling for all date calculations.
- JSON-RPC stdio protocol with health and deliver methods.
