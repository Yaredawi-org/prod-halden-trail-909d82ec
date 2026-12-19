import json
import os
import sys
import re
import hashlib
import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _log(msg: str) -> None:
    sys.stderr.write(msg + "\n")
    sys.stderr.flush()


def _parse_date(val: Any) -> Optional[datetime.date]:
    if val is None:
        return None
    if isinstance(val, datetime.date) and not isinstance(val, datetime.datetime):
        return val
    if isinstance(val, datetime.datetime):
        return val.date()
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return datetime.datetime.fromisoformat(s.replace('Z', '+00:00')).date()
        except Exception:
            pass
        try:
            return datetime.date.fromisoformat(s[:10])
        except Exception:
            _log(f"[warn] failed to parse date: {s}")
            return None
    return None


def _extract_amount(text: str) -> Optional[float]:
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except Exception:
            return None
    return None


def _get_body_text(payload: Dict[str, Any]) -> str:
    for key in ('message', 'description', 'body', 'text'):
        v = payload.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ''


def _get_subject(payload: Dict[str, Any]) -> str:
    v = payload.get('subject')
    if isinstance(v, str):
        return v.strip()
    return ''


def _is_hardware_request(payload: Dict[str, Any]) -> bool:
    subject = _get_subject(payload).lower()
    body = _get_body_text(payload).lower()
    combined = subject + ' ' + body
    return ('hardware' in combined) or ('equipment' in combined) or ('laptop' in combined) or ('monitor' in combined) or ('device' in combined)


def _is_refund_request(payload: Dict[str, Any]) -> bool:
    subject = _get_subject(payload).lower()
    body = _get_body_text(payload).lower()
    combined = subject + ' ' + body
    return ('refund' in combined) or ('reimbursement' in combined)


def _get_asset_id(payload: Dict[str, Any]) -> Optional[str]:
    for key in ('asset_id', 'asset', 'equipment_id', 'device_id'):
        v = payload.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _get_user_id(payload: Dict[str, Any]) -> Optional[str]:
    for key in ('user_id', 'requester_id', 'employee_id', 'owner_id'):
        v = payload.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _get_amount(payload: Dict[str, Any]) -> Optional[float]:
    for key in ('amount', 'amount_usd', 'value', 'cost', 'price'):
        v = payload.get(key)
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v.replace(',', '').replace('$', '').strip())
            except Exception:
                pass
    text = _get_subject(payload) + ' ' + _get_body_text(payload)
    return _extract_amount(text)


def _make_idempotency_key(tool_name: str, *parts: str) -> str:
    data = tool_name + '|' + '|'.join(parts)
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def _world_call(req_id: str, tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    call = {
        "id": req_id,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    sys.stdout.write(json.dumps(call, separators=(',', ':')) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world.call response"
    try:
        resp = json.loads(line)
    except Exception as e:
        return None, f"invalid JSON from world.call: {e}"
    if "error" in resp:
        return None, str(resp["error"])
    return resp.get("result"), None


def _load_mold() -> Dict[str, Any]:
    script_dir = Path(__file__).parent
    mold_path = script_dir / "mold.json"
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)


def _load_state(state_path: Optional[str]) -> Dict[str, Any]:
    if state_path and os.path.exists(state_path):
        try:
            with open(state_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            _log(f"[warn] failed to load state from {state_path}: {e}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def _save_state(state: Dict[str, Any], state_path: Optional[str]) -> None:
    if not state_path:
        return
    tmp = state_path + ".tmp"
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        os.replace(tmp, state_path)
    except Exception as e:
        _log(f"[warn] failed to save state to {state_path}: {e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def _is_processed(state: Dict[str, Any], event_id: str) -> bool:
    return event_id in state.get("processed_events", [])


def _mark_processed(state: Dict[str, Any], event_id: str) -> None:
    lst = state.setdefault("processed_events", [])
    if event_id not in lst:
        lst.append(event_id)


def _store_pending(state: Dict[str, Any], approval_id: str, action: Dict[str, Any]) -> None:
    state.setdefault("pending_approvals", {})[approval_id] = action


def _pop_pending(state: Dict[str, Any], approval_id: str) -> Optional[Dict[str, Any]]:
    return state.get("pending_approvals", {}).pop(approval_id, None)


def _record_completed(state: Dict[str, Any], key: str, value: Any) -> None:
    state.setdefault("completed_actions", {})[key] = value


def _handle_ticket_created(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], virtual_now: datetime.date, req_id: str, event_id: str) -> Dict[str, Any]:
    payload = params.get("payload", {}) or {}
    ticket_id = payload.get("ticket_id") or payload.get("id") or event_id
    policy = mold.get("policy_params", {})
    threshold = policy.get("hardware_request_approval_threshold_usd", 300)
    approval_channel = policy.get("approval_channel", "#it-ops")
    standard_duration = policy.get("standard_loan_duration_days", 14)

    amount = _get_amount(payload)
    asset_id = _get_asset_id(payload)
    user_id = _get_user_id(payload)

    if _is_refund_request(payload):
        return _handle_refund_ticket(payload, ticket_id, mold, state, virtual_now, req_id, event_id)

    if _is_hardware_request(payload):
        if amount is None:
            return {"status": "rejected", "summary": f"Hardware request {ticket_id} missing amount (R1) under {mold.get('version', 'v1')}"}
        if amount > threshold:
            summary = f"Hardware request {ticket_id} amount ${amount:.2f} exceeds threshold ${threshold:.2f}; requesting approval"
            idem = _make_idempotency_key("teamchat_request_approval", ticket_id, str(amount))
            result, err = _world_call(req_id + ".a1", "teamchat_request_approval", {
                "channel": approval_channel,
                "summary": f"Hardware request {ticket_id}: ${amount:.2f} (threshold ${threshold:.2f})"
            }, idem)
            if err:
                return {"status": "rejected", "summary": f"Approval request failed: {err} (R1) under {mold.get('version', 'v1')}"}
            approval_id = result.get("approval_id") if isinstance(result, dict) else None
            if not approval_id:
                return {"status": "rejected", "summary": f"Approval request returned no approval_id (R1) under {mold.get('version', 'v1')}"}
            _store_pending(state, approval_id, {
                "type": "hw_provision",
                "ticket_id": ticket_id,
                "asset_id": asset_id,
                "user_id": user_id,
                "amount": amount,
                "virtual_now": virtual_now.isoformat()
            })
            idem_note = _make_idempotency_key("helpdesk_note", ticket_id, approval_id)
            _, _ = _world_call(req_id + ".n1", "helpdesk_note", {
                "ticket_id": ticket_id,
                "note": f"Approval requested via {approval_id} for hardware request ${amount:.2f}"
            }, idem_note)
            return {"status": "deferred", "summary": f"Approval requested for {ticket_id} (${amount:.2f}) via {approval_id} (R1) under {mold.get('version', 'v1')}"}
        else:
            idem_note = _make_idempotency_key("helpdesk_note", ticket_id, "auto-approved")
            _, _ = _world_call(req_id + ".n2", "helpdesk_note", {
                "ticket_id": ticket_id,
                "note": f"Hardware request ${amount:.2f} within threshold ${threshold:.2f}; auto-approved"
            }, idem_note)
            if asset_id and user_id:
                due_date = virtual_now + datetime.timedelta(days=standard_duration)
                idem_loan = _make_idempotency_key("assets_assign_loan", asset_id, user_id, due_date.isoformat())
                _, _ = _world_call(req_id + ".l1", "assets_assign_loan", {
                    "asset_id": asset_id,
                    "user_id": user_id,
                    "due_date": due_date.isoformat() + "T00:00:00Z"
                }, idem_loan)
                _, _ = _world_call(req_id + ".s1", "helpdesk_set_status", {
                    "ticket_id": ticket_id,
                    "status": "provisioned"
                }, _make_idempotency_key("helpdesk_set_status", ticket_id, "provisioned"))
                _, _ = _world_call(req_id + ".r1", "helpdesk_reply", {
                    "ticket_id": ticket_id,
                    "message": f"Hardware request auto-approved. Loan provisioned for asset {asset_id} to user {user_id}, due {due_date.isoformat()}."
                }, _make_idempotency_key("helpdesk_reply", ticket_id, "provisioned"))
                return {"status": "handled", "summary": f"Hardware request {ticket_id} auto-approved and provisioned (R1) under {mold.get('version', 'v1')}"}
            else:
                return {"status": "handled", "summary": f"Hardware request {ticket_id} auto-approved (no asset/user for loan) (R1) under {mold.get('version', 'v1')}"}
    return {"status": "handled", "summary": f"Ticket {ticket_id} not a hardware or refund request (R1) under {mold.get('version', 'v1')}"}


def _handle_refund_ticket(payload: Dict[str, Any], ticket_id: str, mold: Dict[str, Any], state: Dict[str, Any], virtual_now: datetime.date, req_id: str, event_id: str) -> Dict[str, Any]:
    policy = mold.get("policy_params", {})
    approval_channel = policy.get("approval_channel", "#it-ops")
    standard_duration = policy.get("standard_loan_duration_days", 14)
    asset_id = _get_asset_id(payload)

    if not asset_id:
        return {"status": "rejected", "summary": f"Refund ticket {ticket_id} missing asset_id (R4) under {mold.get('version', 'v1')}"}

    result, err = _world_call(req_id + ".ll1", "loans_list_active", {}, None)
    if err:
        return {"status": "rejected", "summary": f"Failed to list loans: {err} (R4) under {mold.get('version', 'v1')}"}

    loans = []
    if isinstance(result, dict):
        for key in ("loans", "records", "items"):
            val = result.get(key)
            if isinstance(val, list):
                loans = val
                break
            if isinstance(val, dict):
                loans = list(val.values())
                break
    elif isinstance(result, list):
        loans = result

    matching_loan = None
    for loan in loans:
        if isinstance(loan, dict) and loan.get("asset_id") == asset_id:
            matching_loan = loan
            break

    if matching_loan:
        loan_duration = matching_loan.get("loan_duration_days")
        due_date = _parse_date(matching_loan.get("due_date"))
        if isinstance(loan_duration, (int, float)) and loan_duration <= standard_duration and due_date and due_date >= virtual_now:
            _, _ = _world_call(req_id + ".s1", "helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "resolved"
            }, _make_idempotency_key("helpdesk_set_status", ticket_id, "resolved"))
            _, _ = _world_call(req_id + ".r1", "helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Refund auto-approved: loan for asset {asset_id} is within standard duration ({loan_duration} days) and not overdue (due {due_date.isoformat()})."
            }, _make_idempotency_key("helpdesk_reply", ticket_id, "resolved"))
            return {"status": "handled", "summary": f"Refund ticket {ticket_id} auto-resolved for asset {asset_id} (R4) under {mold.get('version', 'v1')}"}

    idem = _make_idempotency_key("teamchat_request_approval", ticket_id, asset_id)
    result, err = _world_call(req_id + ".a1", "teamchat_request_approval", {
        "channel": approval_channel,
        "summary": f"Refund exception review for ticket {ticket_id}, asset {asset_id}"
    }, idem)
    if err:
        return {"status": "rejected", "summary": f"Approval request failed: {err} (R4) under {mold.get('version', 'v1')}"}
    approval_id = result.get("approval_id") if isinstance(result, dict) else None
    if not approval_id:
        return {"status": "rejected", "summary": f"Approval request returned no approval_id (R4) under {mold.get('version', 'v1')}"}
    _store_pending(state, approval_id, {
        "type": "refund_approval",
        "ticket_id": ticket_id,
        "asset_id": asset_id
    })
    return {"status": "deferred", "summary": f"Refund ticket {ticket_id} sent for exception review via {approval_id} (R4) under {mold.get('version', 'v1')}"}


def _handle_approval_decided(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], virtual_now: datetime.date, req_id: str, event_id: str) -> Dict[str, Any]:
    payload = params.get("payload", {}) or {}
    approval_id = payload.get("approval_id") or payload.get("id")
    approved = payload.get("approved")
    if approved is None:
        decision = payload.get("decision")
        if isinstance(decision, str):
            approved = decision.strip().lower() == "approved"
    if approval_id is None or approved is None:
        return {"status": "rejected", "summary": f"Approval decision missing approval_id or approved (R2) under {mold.get('version', 'v1')}"}

    pending = _pop_pending(state, approval_id)
    if not pending:
        return {"status": "handled", "summary": f"No pending action for approval {approval_id} (R2) under {mold.get('version', 'v1')}"}

    action_type = pending.get("type")
    if not approved:
        if action_type == "hw_provision":
            ticket_id = pending.get("ticket_id")
            if ticket_id:
                _, _ = _world_call(req_id + ".s1", "helpdesk_set_status", {
                    "ticket_id": ticket_id,
                    "status": "rejected"
                }, _make_idempotency_key("helpdesk_set_status", ticket_id, "rejected"))
                _, _ = _world_call(req_id + ".r1", "helpdesk_reply", {
                    "ticket_id": ticket_id,
                    "message": "Hardware request approval denied."
                }, _make_idempotency_key("helpdesk_reply", ticket_id, "rejected"))
        elif action_type == "refund_approval":
            ticket_id = pending.get("ticket_id")
            if ticket_id:
                _, _ = _world_call(req_id + ".s1", "helpdesk_set_status", {
                    "ticket_id": ticket_id,
                    "status": "rejected"
                }, _make_idempotency_key("helpdesk_set_status", ticket_id, "rejected"))
                _, _ = _world_call(req_id + ".r1", "helpdesk_reply", {
                    "ticket_id": ticket_id,
                    "message": "Refund request denied after exception review."
                }, _make_idempotency_key("helpdesk_reply", ticket_id, "rejected"))
        return {"status": "handled", "summary": f"Approval {approval_id} denied; action rejected (R2) under {mold.get('version', 'v1')}"}

    if action_type == "hw_provision":
        ticket_id = pending.get("ticket_id")
        asset_id = pending.get("asset_id")
        user_id = pending.get("user_id")
        policy = mold.get("policy_params", {})
        standard_duration = policy.get("standard_loan_duration_days", 14)
        if not (ticket_id and asset_id and user_id):
            return {"status": "rejected", "summary": f"Missing fields for loan provisioning (R2) under {mold.get('version', 'v1')}"}
        due_date = virtual_now + datetime.timedelta(days=standard_duration)
        _, _ = _world_call(req_id + ".l1", "assets_assign_loan", {
            "asset_id": asset_id,
            "user_id": user_id,
            "due_date": due_date.isoformat() + "T00:00:00Z"
        }, _make_idempotency_key("assets_assign_loan", asset_id, user_id, due_date.isoformat()))
        _, _ = _world_call(req_id + ".s1", "helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "provisioned"
        }, _make_idempotency_key("helpdesk_set_status", ticket_id, "provisioned"))
        _, _ = _world_call(req_id + ".r1", "helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Hardware request approved. Loan provisioned for asset {asset_id} to user {user_id}, due {due_date.isoformat()}."
        }, _make_idempotency_key("helpdesk_reply", ticket_id, "provisioned"))
        return {"status": "handled", "summary": f"Hardware request {ticket_id} approved and provisioned (R2) under {mold.get('version', 'v1')}"}
    elif action_type == "refund_approval":
        ticket_id = pending.get("ticket_id")
        if ticket_id:
            _, _ = _world_call(req_id + ".s1", "helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "resolved"
            }, _make_idempotency_key("helpdesk_set_status", ticket_id, "resolved"))
            _, _ = _world_call(req_id + ".r1", "helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": "Refund request approved after exception review."
            }, _make_idempotency_key("helpdesk_reply", ticket_id, "resolved"))
            return {"status": "handled", "summary": f"Refund ticket {ticket_id} approved after review (R2) under {mold.get('version', 'v1')}"}
    return {"status": "handled", "summary": f"Approval {approval_id} processed for unknown action type (R2) under {mold.get('version', 'v1')}"}


def _handle_schedule_overdue_check(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], virtual_now: datetime.date, req_id: str, event_id: str) -> Dict[str, Any]:
    policy = mold.get("policy_params", {})
    overdue_channel = policy.get("overdue_check_channel", "#it-ops")

    result, err = _world_call(req_id + ".ll1", "loans_list_active", {}, None)
    if err:
        return {"status": "rejected", "summary": f"Failed to list loans: {err} (R3) under {mold.get('version', 'v1')}"}

    loans = []
    if isinstance(result, dict):
        for key in ("loans", "records", "items"):
            val = result.get(key)
            if isinstance(val, list):
                loans = val
                break
            if isinstance(val, dict):
                loans = list(val.values())
                break
    elif isinstance(result, list):
        loans = result

    flagged = 0
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        due_date = _parse_date(loan.get("due_date"))
        if due_date and due_date < virtual_now:
            asset_id = loan.get("asset_id", "unknown")
            user_id = loan.get("user_id", "unknown")
            loan_id = loan.get("id", "unknown")
            msg = f"Overdue loan {loan_id}: asset {asset_id} assigned to user {user_id}, due {due_date.isoformat()}"
            idem = _make_idempotency_key("teamchat_post", loan_id, due_date.isoformat())
            _, _ = _world_call(req_id + f".p{flagged}", "teamchat_post", {
                "channel": overdue_channel,
                "message": msg
            }, idem)
            ticket_id = loan.get("ticket_id")
            if ticket_id:
                _, _ = _world_call(req_id + f".n{flagged}", "helpdesk_note", {
                    "ticket_id": ticket_id,
                    "note": f"Loan {loan_id} flagged overdue (due {due_date.isoformat()})"
                }, _make_idempotency_key("helpdesk_note", ticket_id, loan_id, due_date.isoformat()))
            flagged += 1
    return {"status": "handled", "summary": f"Overdue check flagged {flagged} loans (R3) under {mold.get('version', 'v1')}"}


def main() -> None:
    mold = _load_mold()
    version = mold.get("version", "v1")
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    state = _load_state(state_path)

    _log(f"[init] Halden Trail policy engine {version} started; state_path={state_path or 'in-memory'}")

    req_counter = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req_counter += 1
        try:
            req = json.loads(line)
        except Exception as e:
            _log(f"[warn] invalid JSON request: {e}")
            continue

        req_id = req.get("id", f"req-{req_counter}")
        method = req.get("method")
        params = req.get("params", {}) or {}

        if method == "health":
            resp = {"id": req_id, "result": {"ok": True, "version": version}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue

        if method != "deliver":
            resp = {"id": req_id, "error": f"unknown method: {method}"}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue

        kind = params.get("kind", "")
        virtual_now_str = params.get("virtual_now", "")
        virtual_now = _parse_date(virtual_now_str) or datetime.date.today()
        event_id = params.get("payload", {}).get("event_id") or f"evt-{req_counter}-{hashlib.sha256(line.encode()).hexdigest()[:8]}"

        if _is_processed(state, event_id):
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored under {version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue

        try:
            if kind == "ticket.created":
                result = _handle_ticket_created(params, mold, state, virtual_now, req_id, event_id)
            elif kind == "approval.decided":
                result = _handle_approval_decided(params, mold, state, virtual_now, req_id, event_id)
            elif kind == "schedule.overdue_check":
                result = _handle_schedule_overdue_check(params, mold, state, virtual_now, req_id, event_id)
            else:
                result = {"status": "rejected", "summary": f"Unknown event kind: {kind} under {version}"}
        except Exception as e:
            _log(f"[error] handling {kind}: {e}")
            result = {"status": "rejected", "summary": f"Internal error: {e} under {version}"}

        if result.get("status") in ("handled", "deferred"):
            _mark_processed(state, event_id)
        _save_state(state, state_path)

        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
