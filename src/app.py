import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path

def _log(msg: str) -> None:
    sys.stderr.write(msg + "\n")
    sys.stderr.flush()

def _read_mold() -> dict:
    mold_path = Path(__file__).with_name("mold.json")
    try:
        with mold_path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        _log(f"[fatal] Failed to read mold.json: {e}")
        sys.exit(1)

def _load_state(path: str | None) -> dict:
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            _log(f"[warn] Failed to load state from {path}: {e}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}

def _save_state(path: str | None, state: dict) -> None:
    if not path:
        return
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, separators=(',', ':'))
        os.replace(tmp, path)
    except Exception as e:
        _log(f"[warn] Failed to save state to {path}: {e}")

def _parse_date(val: str | None) -> datetime.date | None:
    if not val:
        return None
    try:
        if 'T' in val:
            dt = datetime.datetime.fromisoformat(val.replace('Z', '+00:00'))
            return dt.date()
        return datetime.date.fromisoformat(val[:10])
    except Exception as e:
        _log(f"[warn] Date parse failed for '{val}': {e}")
        return None

def _extract_amount(text: str) -> float | None:
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except ValueError:
            return None
    return None

def _get_body(payload: dict) -> str:
    for k in ("message", "description", "body", "text"):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""

def _make_idempotency_key(*parts: str) -> str:
    h = hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]
    return f"idem-{h}"

def _world_call(tool: str, args: dict, idem_key: str | None) -> dict | None:
    cid = _make_idempotency_key("call", tool, idem_key or "")
    req = {"id": cid, "method": "world.call", "params": {"tool_name": tool, "arguments": args, "idempotency_key": idem_key}}
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        _log("[error] EOF reading world.call response")
        return None
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as e:
        _log(f"[error] Invalid JSON from world.call: {e}")
        return None
    if "error" in resp:
        _log(f"[error] world.call {tool} error: {resp['error']}")
        return None
    return resp.get("result")

def _handle_ticket_created(mold: dict, state: dict, virtual_now: str, payload: dict, req_id: str) -> dict:
    ticket_id = payload.get("ticket_id") or payload.get("id") or ""
    subject = payload.get("subject") or ""
    body = _get_body(payload)
    combined = f"{subject} {body}"
    
    amount = None
    for k in ("amount", "amount_usd"):
        v = payload.get(k)
        if isinstance(v, (int, float)):
            amount = float(v)
            break
    if amount is None:
        amount = _extract_amount(combined)
    
    asset_id = payload.get("asset_id")
    user_id = payload.get("user_id")
    
    threshold = mold.get("policy_params", {}).get("hardware_request_approval_threshold_usd", 300)
    approval_channel = mold.get("policy_params", {}).get("approval_channel", "#it-ops")
    
    is_hardware = any(kw in combined.lower() for kw in ("hardware", "laptop", "monitor", "equipment", "device"))
    is_refund = any(kw in combined.lower() for kw in ("refund", "reimburse", "return"))
    
    if is_refund and not is_hardware:
        loan_resp = _world_call("loans_list_active", {}, None)
        loan = None
        if loan_resp:
            loans = loan_resp.get("loans") or loan_resp.get("records") or loan_resp.get("items") or []
            for ln in loans:
                if ln.get("asset_id") == asset_id:
                    loan = ln
                    break
        std_duration = mold.get("policy_params", {}).get("standard_loan_duration_days", 14)
        vdate = _parse_date(virtual_now)
        if loan and loan.get("loan_duration_days", 0) <= std_duration:
            due = _parse_date(loan.get("due_date"))
            if due and vdate and due >= vdate:
                _world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "resolved", "idempotency_key": _make_idempotency_key("status", ticket_id, "resolved")}, _make_idempotency_key("status", ticket_id, "resolved"))
                _world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Refund auto-approved: loan {loan.get('id')} is within standard duration and not overdue.", "idempotency_key": _make_idempotency_key("reply", ticket_id, "auto")}, _make_idempotency_key("reply", ticket_id, "auto"))
                return {"status": "handled", "summary": f"Refund ticket {ticket_id} auto-resolved (R4) under {mold.get('version','v1')}"}
        if asset_id:
            summary = f"Refund exception review for ticket {ticket_id} (asset {asset_id})"
            resp = _world_call("teamchat_request_approval", {"channel": approval_channel, "summary": summary, "idempotency_key": _make_idempotency_key("approval", "refund", ticket_id)}, _make_idempotency_key("approval", "refund", ticket_id))
            if resp and resp.get("approval_id"):
                state["pending_approvals"][resp["approval_id"]] = {"type": "refund_exception", "ticket_id": ticket_id, "asset_id": asset_id}
                return {"status": "deferred", "summary": f"Refund exception approval requested for {ticket_id} via {resp['approval_id']} (R4) under {mold.get('version','v1')}"}
            return {"status": "rejected", "summary": f"Failed to request refund exception approval for {ticket_id} (R4) under {mold.get('version','v1')}"}
        return {"status": "rejected", "summary": f"Refund ticket {ticket_id} missing asset_id (R4) under {mold.get('version','v1')}"}
    
    if is_hardware:
        if amount is not None and amount > threshold:
            summary = f"Hardware request {ticket_id} (${amount:.2f}) exceeds ${threshold:.2f} threshold"
            resp = _world_call("teamchat_request_approval", {"channel": approval_channel, "summary": summary, "idempotency_key": _make_idempotency_key("approval", "hw", ticket_id)}, _make_idempotency_key("approval", "hw", ticket_id))
            if resp and resp.get("approval_id"):
                state["pending_approvals"][resp["approval_id"]] = {"type": "hardware_request", "ticket_id": ticket_id, "asset_id": asset_id, "user_id": user_id, "amount": amount}
                _world_call("helpdesk_note", {"ticket_id": ticket_id, "note": f"Approval requested via {resp['approval_id']} for ${amount:.2f}", "idempotency_key": _make_idempotency_key("note", ticket_id, resp['approval_id'])}, _make_idempotency_key("note", ticket_id, resp['approval_id']))
                return {"status": "deferred", "summary": f"Approval requested for {ticket_id} (${amount:.2f}) via {resp['approval_id']} (R1) under {mold.get('version','v1')}"}
            return {"status": "rejected", "summary": f"Failed to request approval for {ticket_id} (R1) under {mold.get('version','v1')}"}
        elif asset_id and user_id:
            vdate = _parse_date(virtual_now)
            if not vdate:
                return {"status": "rejected", "summary": f"Invalid virtual_now for loan provisioning (R1) under {mold.get('version','v1')}"}
            std_duration = mold.get("policy_params", {}).get("standard_loan_duration_days", 14)
            due_dt = datetime.datetime.combine(vdate, datetime.time.min) + datetime.timedelta(days=std_duration)
            due_iso = due_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            idem = _make_idempotency_key("loan", ticket_id, asset_id, user_id)
            _world_call("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id, "due_date": due_iso, "idempotency_key": idem}, idem)
            _world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "provisioned", "idempotency_key": _make_idempotency_key("status", ticket_id, "provisioned")}, _make_idempotency_key("status", ticket_id, "provisioned"))
            _world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Hardware loan provisioned: asset {asset_id} assigned to {user_id}, due {due_iso[:10]}.", "idempotency_key": _make_idempotency_key("reply", ticket_id, "provisioned")}, _make_idempotency_key("reply", ticket_id, "provisioned"))
            return {"status": "handled", "summary": f"Hardware request {ticket_id} provisioned directly (R1) under {mold.get('version','v1')}"}
        else:
            missing = []
            if not asset_id:
                missing.append("asset_id")
            if not user_id:
                missing.append("user_id")
            _world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Hardware request missing required fields: {', '.join(missing)}. Please provide asset ID and user ID.", "idempotency_key": _make_idempotency_key("reply", ticket_id, "missing")}, _make_idempotency_key("reply", ticket_id, "missing"))
            return {"status": "rejected", "summary": f"Hardware request {ticket_id} missing {', '.join(missing)} (R1) under {mold.get('version','v1')}"}
    
    return {"status": "handled", "summary": f"Ticket {ticket_id} acknowledged (no matching rule) under {mold.get('version','v1')}"}

def _handle_approval_decided(mold: dict, state: dict, virtual_now: str, payload: dict, req_id: str) -> dict:
    approval_id = payload.get("approval_id") or payload.get("id") or ""
    approved = payload.get("approved")
    if approved is None:
        decision = payload.get("decision")
        if isinstance(decision, str):
            approved = decision.lower() == "approved"
    if approved is None:
        return {"status": "rejected", "summary": f"Approval decision missing approved/decision field (R2) under {mold.get('version','v1')}"}
    
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"Approval {approval_id} not found or already processed (R2) under {mold.get('version','v1')}"}
    
    if not approved:
        ticket_id = pending.get("ticket_id", "")
        if ticket_id:
            _world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": "Your hardware request was not approved.", "idempotency_key": _make_idempotency_key("reply", ticket_id, "denied")}, _make_idempotency_key("reply", ticket_id, "denied"))
            _world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "rejected", "idempotency_key": _make_idempotency_key("status", ticket_id, "rejected")}, _make_idempotency_key("status", ticket_id, "rejected"))
        return {"status": "handled", "summary": f"Approval {approval_id} rejected for {pending.get('ticket_id','')} (R2) under {mold.get('version','v1')}"}
    
    ptype = pending.get("type")
    if ptype == "hardware_request":
        ticket_id = pending.get("ticket_id", "")
        asset_id = pending.get("asset_id")
        user_id = pending.get("user_id")
        if not asset_id or not user_id:
            if ticket_id:
                _world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": "Approved hardware request missing asset_id or user_id; cannot provision.", "idempotency_key": _make_idempotency_key("reply", ticket_id, "missing")}, _make_idempotency_key("reply", ticket_id, "missing"))
            return {"status": "rejected", "summary": f"Hardware request {ticket_id} missing asset_id or user_id (R2) under {mold.get('version','v1')}"}
        vdate = _parse_date(virtual_now)
        if not vdate:
            return {"status": "rejected", "summary": f"Invalid virtual_now for loan provisioning (R2) under {mold.get('version','v1')}"}
        std_duration = mold.get("policy_params", {}).get("standard_loan_duration_days", 14)
        due_dt = datetime.datetime.combine(vdate, datetime.time.min) + datetime.timedelta(days=std_duration)
        due_iso = due_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        idem = _make_idempotency_key("loan", ticket_id, asset_id, user_id)
        _world_call("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id, "due_date": due_iso, "idempotency_key": idem}, idem)
        _world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "provisioned", "idempotency_key": _make_idempotency_key("status", ticket_id, "provisioned")}, _make_idempotency_key("status", ticket_id, "provisioned"))
        _world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Hardware loan provisioned: asset {asset_id} assigned to {user_id}, due {due_iso[:10]}.", "idempotency_key": _make_idempotency_key("reply", ticket_id, "provisioned")}, _make_idempotency_key("reply", ticket_id, "provisioned"))
        return {"status": "handled", "summary": f"Hardware request {ticket_id} provisioned after approval (R2) under {mold.get('version','v1')}"}
    elif ptype == "refund_exception":
        ticket_id = pending.get("ticket_id", "")
        _world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "resolved", "idempotency_key": _make_idempotency_key("status", ticket_id, "resolved")}, _make_idempotency_key("status", ticket_id, "resolved"))
        _world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": "Refund exception approved and resolved.", "idempotency_key": _make_idempotency_key("reply", ticket_id, "exception_approved")}, _make_idempotency_key("reply", ticket_id, "exception_approved"))
        return {"status": "handled", "summary": f"Refund exception {ticket_id} approved and resolved (R4) under {mold.get('version','v1')}"}
    
    return {"status": "handled", "summary": f"Approval {approval_id} processed (unknown type) under {mold.get('version','v1')}"}

def _handle_schedule_overdue_check(mold: dict, state: dict, virtual_now: str, payload: dict, req_id: str) -> dict:
    vdate = _parse_date(virtual_now)
    if not vdate:
        return {"status": "rejected", "summary": f"Invalid virtual_now for overdue check (R3) under {mold.get('version','v1')}"}
    
    loan_resp = _world_call("loans_list_active", {}, None)
    if not loan_resp:
        return {"status": "handled", "summary": f"Overdue check completed (no loan data) (R3) under {mold.get('version','v1')}"}
    
    loans = loan_resp.get("loans") or loan_resp.get("records") or loan_resp.get("items") or []
    overdue_channel = mold.get("policy_params", {}).get("overdue_check_channel", "#it-ops")
    flagged = 0
    for loan in loans:
        due = _parse_date(loan.get("due_date"))
        if due and due < vdate:
            asset_id = loan.get("asset_id", "unknown")
            user_id = loan.get("user_id", "unknown")
            loan_id = loan.get("id", "unknown")
            msg = f"Overdue loan {loan_id}: asset {asset_id} assigned to {user_id}, due {due.isoformat()}"
            _world_call("teamchat_post", {"channel": overdue_channel, "message": msg, "idempotency_key": _make_idempotency_key("overdue", loan_id, due.isoformat())}, _make_idempotency_key("overdue", loan_id, due.isoformat()))
            ticket_id = loan.get("ticket_id")
            if ticket_id:
                _world_call("helpdesk_note", {"ticket_id": ticket_id, "note": f"Loan {loan_id} flagged overdue as of {virtual_now[:10]}", "idempotency_key": _make_idempotency_key("note", ticket_id, "overdue", due.isoformat())}, _make_idempotency_key("note", ticket_id, "overdue", due.isoformat()))
            flagged += 1
    return {"status": "handled", "summary": f"Overdue check flagged {flagged} loans (R3) under {mold.get('version','v1')}"}

def main() -> None:
    mold = _read_mold()
    version = mold.get("version", "v1")
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    state = _load_state(state_path)
    
    _log(f"[init] Halden Trail policy engine {version} started, state_path={state_path or 'memory'}")
    
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            _log(f"[warn] Invalid JSON input: {e}")
            continue
        
        req_id = req.get("id", "")
        method = req.get("method", "")
        params = req.get("params", {}) or {}
        
        if method == "health":
            resp = {"id": req_id, "result": {"ok": True, "version": version}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        if method != "deliver":
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method} under {version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload", {}) or {}
        
        event_id = payload.get("event_id")
        if not event_id:
            event_id = _make_idempotency_key("event", kind, virtual_now, json.dumps(payload, sort_keys=True)[:64])
        
        if event_id in state["processed_events"]:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored under {version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        try:
            if kind == "ticket.created":
                result = _handle_ticket_created(mold, state, virtual_now, payload, req_id)
            elif kind == "approval.decided":
                result = _handle_approval_decided(mold, state, virtual_now, payload, req_id)
            elif kind == "schedule.overdue_check":
                result = _handle_schedule_overdue_check(mold, state, virtual_now, payload, req_id)
            else:
                result = {"status": "rejected", "summary": f"Unsupported event kind {kind} under {version}"}
        except Exception as e:
            _log(f"[error] Handler error for {kind}: {e}")
            result = {"status": "rejected", "summary": f"Handler error for {kind}: {e} under {version}"}
        
        state["processed_events"].append(event_id)
        if len(state["processed_events"]) > 10000:
            state["processed_events"] = state["processed_events"][-5000:]
        _save_state(state_path, state)
        
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
