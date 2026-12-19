# Changelog

## v1 (2026-12-15)
- Initial implementation compiled from 2 discovery Q&As.
- Implements RULE_OVERDUE_CHECK_DAILY: daily overdue loan detection with teamchat alerts.
- Implements RULE_HARDWARE_REQUEST_APPROVAL: hardware requests > $300 require approval before loan assignment.
- Implements RULE_IDEMPOTENCY_KEY_REQUIRED: deterministic idempotency keys for all mutating operations.
- State persistence via RUNTIME_STATE_PATH (processed_events, pending_approvals, completed_actions).
- Virtual time handling, structured-first request detection, prompt-injection defense.
