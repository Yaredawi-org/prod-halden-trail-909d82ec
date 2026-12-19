import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)


def load_mold() -> Dict[str, Any]:
    script_dir = Path(__file__).parent
    mold_path = script_dir / "mold.json"
    with mold_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def parse_date_flexible(date_str: str) -> Optional[datetime.date]:
    if not date_str:
        return None
    try:
        if 'T' in date_str:
            dt = datetime.datetime.fromisoformat(date_str.replace('Z', '+00:00'))
            return dt.date()
        else:
            return datetime.date.fromisoformat(date_str)
    except Exception as ex:
        eprint(f"[WARN] Failed to parse date '{date_str}': {ex}")
        return None


def extract_amount(text: str) -> Optional[float]:
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except ValueError:
            return None
    return None


def get_amount_from_payload(payload: Dict[str, Any]) -> Optional[float]:
    for key in ('amount', 'amount_usd', 'value', 'cost', 'price'):
        val = payload.get(key)
        if val is not None:
            try:
                return float(val)
            except (ValueError, TypeError):
                continue
    return None


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    data = tool_name + "|" + "|".join(parts)
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def read_state(state_path: Optional[str]) -> Dict[str, Any]:
    if state_path and os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as ex:
            eprint(f"[WARN] Failed to load state from {state_path}: {ex}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def write_state(state: Dict[str, Any], state_path: Optional[str]) -> None:
    if not state_path:
        return
    tmp_path = state_path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, separators=(',', ':'))
        os.replace(tmp_path, state_path)
    except Exception as ex:
        eprint(f"[WARN] Failed to write state to {state_path}: {ex}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    cid = make_idempotency_key("call", tool_name, idempotency_key or "")
    req = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world.call response"
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as ex:
        return None, f"Invalid JSON from world.call: {ex}"
    if "error" in resp:
        return None, resp["error"]
    return resp.get("result"), None


def handle_overdue_check(virtual_now: str, state: Dict[str, Any], mold: Dict[str, Any], state_path: Optional[str]) -> Dict[str, Any]:
    policy = mold.get("policy_params", {})
    loan_duration = int(policy.get("loan_duration_days", 14))
    approval_channel = policy.get("approval_channel", "#it-ops")
    
    vnow_date = parse_date_flexible(virtual_now)
    if not vnow_date:
        return {"status": "rejected", "summary": f"Invalid virtual_now date: {virtual_now} (RULE-001) under {mold.get('version', 'v1')}"}
    
    result, err = world_call("loans_list_active", {}, None)
    if err:
        return {"status": "rejected", "summary": f"Failed to list active loans: {err} (RULE-001) under {mold.get('version', 'v1')}"}
    
    loans = []
    if isinstance(result, dict):
        for key in ("loans", "records", "items", "data"):
            val = result.get(key)
            if isinstance(val, list):
                loans = val
                break
            elif isinstance(val, dict):
                loans = list(val.values())
                break
    elif isinstance(result, list):
        loans = result
    
    overdue_count = 0
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        loan_id = loan.get("loan_id") or loan.get("id") or loan.get("loanId")
        if not loan_id:
            continue
        start_date_str = loan.get("start_date") or loan.get("loan_date") or loan.get("created_at")
        start_date = parse_date_flexible(start_date_str) if start_date_str else None
        if not start_date:
            continue
        age_days = (vnow_date - start_date).days
        if age_days > loan_duration:
            asset = loan.get("asset_id") or loan.get("asset") or loan.get("item") or "unknown"
            user = loan.get("user_id") or loan.get("user") or loan.get("borrower") or "unknown"
            msg = f"OVERDUE LOAN: Loan {loan_id} (asset {asset}, user {user}) is {age_days} days old (threshold: {loan_duration} days). Please review."
            idem_key = make_idempotency_key("teamchat_post", str(loan_id), virtual_now)
            _, post_err = world_call("teamchat_post", {"channel": approval_channel, "message": msg}, idem_key)
            if not post_err:
                overdue_count += 1
    
    if overdue_count == 0:
        return {"status": "handled", "summary": f"No overdue loans found (RULE-001) under {mold.get('version', 'v1')}"}
    return {"status": "handled", "summary": f"Posted {overdue_count} overdue loan(s) to {approval_channel} (RULE-001) under {mold.get('version', 'v1')}"}


def handle_hardware_request(payload: Dict[str, Any], virtual_now: str, state: Dict[str, Any], mold: Dict[str, Any], state_path: Optional[str]) -> Dict[str, Any]:
    policy = mold.get("policy_params", {})
    threshold = float(policy.get("hardware_approval_threshold_usd", 300))
    approval_channel = policy.get("approval_channel", "#it-ops")
    
    amount = get_amount_from_payload(payload)
    if amount is None:
        subject = payload.get("subject", "")
        body = payload.get("message") or payload.get("description") or payload.get("body") or payload.get("text") or ""
        combined = f"{subject} {body}"
        amount = extract_amount(combined)
    
    if amount is None:
        return {"status": "rejected", "summary": f"Hardware request missing amount; cannot evaluate threshold (RULE-002) under {mold.get('version', 'v1')}"}
    
    if amount <= threshold:
        asset_id = payload.get("asset_id") or payload.get("asset") or payload.get("item_id") or payload.get("item")
        user_id = payload.get("user_id") or payload.get("user") or payload.get("requester")
        if not asset_id or not user_id:
            return {"status": "rejected", "summary": f"Hardware request below threshold but missing asset_id or user_id (RULE-002) under {mold.get('version', 'v1')}"}
        idem_key = make_idempotency_key("assets_assign_loan", str(asset_id), str(user_id), virtual_now)
        _, err = world_call("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id}, idem_key)
        if err:
            return {"status": "rejected", "summary": f"Failed to assign loan: {err} (RULE-002) under {mold.get('version', 'v1')}"}
        return {"status": "handled", "summary": f"Assigned loan for asset {asset_id} to user {user_id} (amount ${amount:.2f} <= ${threshold:.2f}) (RULE-002) under {mold.get('version', 'v1')}"}
    
    request_id = payload.get("request_id") or payload.get("ticket_id") or payload.get("id") or f"req-{virtual_now}-{amount}"
    asset_id = payload.get("asset_id") or payload.get("asset") or payload.get("item_id") or payload.get("item")
    user_id = payload.get("user_id") or payload.get("user") or payload.get("requester")
    
    msg = f"Hardware request {request_id} requires approval: ${amount:.2f} exceeds threshold ${threshold:.2f}. Asset: {asset_id or 'unknown'}, User: {user_id or 'unknown'}."
    idem_key = make_idempotency_key("teamchat_request_approval", str(request_id), str(amount), virtual_now)
    result, err = world_call("teamchat_request_approval", {"channel": approval_channel, "message": msg, "amount_usd": amount}, idem_key)
    if err:
        return {"status": "rejected", "summary": f"Failed to request approval: {err} (RULE-002) under {mold.get('version', 'v1')}"}
    
    approval_id = None
    if isinstance(result, dict):
        approval_id = result.get("approval_id") or result.get("id")
    
    if not approval_id:
        return {"status": "rejected", "summary": f"Approval request returned no approval_id (RULE-002) under {mold.get('version', 'v1')}"}
    
    state["pending_approvals"][approval_id] = {
        "request_id": request_id,
        "asset_id": asset_id,
        "user_id": user_id,
        "amount": amount,
        "virtual_now": virtual_now,
        "status": "pending"
    }
    write_state(state, state_path)
    
    return {"status": "deferred", "summary": f"Approval requested for hardware request {request_id} (${amount:.2f} > ${threshold:.2f}), approval_id={approval_id} (RULE-002) under {mold.get('version', 'v1')}"}


def handle_approval_decision(payload: Dict[str, Any], virtual_now: str, state: Dict[str, Any], mold: Dict[str, Any], state_path: Optional[str]) -> Dict[str, Any]:
    approval_id = payload.get("approval_id") or payload.get("id")
    if not approval_id:
        return {"status": "rejected", "summary": f"Approval decision missing approval_id under {mold.get('version', 'v1')}"}
    
    approved = False
    if "approved" in payload:
        approved = bool(payload["approved"])
    elif "decision" in payload:
        approved = str(payload["decision"]).lower() == "approved"
    
    pending = state["pending_approvals"].get(approval_id)
    if not pending:
        return {"status": "handled", "summary": f"Approval {approval_id} not found or already processed under {mold.get('version', 'v1')}"}
    
    if approved:
        asset_id = pending.get("asset_id")
        user_id = pending.get("user_id")
        if asset_id and user_id:
            idem_key = make_idempotency_key("assets_assign_loan", str(asset_id), str(user_id), pending.get("virtual_now", virtual_now))
            _, err = world_call("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id}, idem_key)
            if err:
                return {"status": "rejected", "summary": f"Failed to assign loan after approval: {err} (RULE-002) under {mold.get('version', 'v1')}"}
            summary = f"Approved and assigned loan for asset {asset_id} to user {user_id} (approval {approval_id}) (RULE-002) under {mold.get('version', 'v1')}"
        else:
            summary = f"Approval {approval_id} approved but missing asset_id or user_id (RULE-002) under {mold.get('version', 'v1')}"
    else:
        summary = f"Approval {approval_id} rejected; no action taken (RULE-002) under {mold.get('version', 'v1')}"
    
    del state["pending_approvals"][approval_id]
    write_state(state, state_path)
    return {"status": "handled", "summary": summary}


def main() -> None:
    mold = load_mold()
    version = mold.get("version", "v1")
    event_kinds = mold.get("event_kinds", [])
    
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    state = read_state(state_path)
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as ex:
            eprint(f"[WARN] Invalid JSON input: {ex}")
            continue
        
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params", {}) or {}
        
        if method == "health":
            resp = {"id": req_id, "result": {"ok": True, "version": version}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        if method != "deliver":
            resp = {"id": req_id, "error": f"Unknown method: {method}"}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload", {}) or {}
        
        event_id = payload.get("event_id")
        if not event_id:
            event_id = f"evt-{kind}-{virtual_now}-{hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:8]}"
        
        if event_id in state["processed_events"]:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event_id {event_id} ignored under {version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        try:
            if kind == "schedule.overdue_check":
                result = handle_overdue_check(virtual_now, state, mold, state_path)
            elif kind in ("ticket.created", "request.created", "hardware.request.created"):
                result = handle_hardware_request(payload, virtual_now, state, mold, state_path)
            elif kind in ("approval.decision", "approval.decided", "teamchat.approval.decision"):
                result = handle_approval_decision(payload, virtual_now, state, mold, state_path)
            else:
                result = {"status": "rejected", "summary": f"Unsupported event kind: {kind} under {version}"}
        except Exception as ex:
            eprint(f"[ERROR] Handler exception: {ex}")
            result = {"status": "rejected", "summary": f"Internal error: {ex} under {version}"}
        
        if result.get("status") in ("handled", "deferred"):
            state["processed_events"].append(event_id)
            write_state(state, state_path)
        
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
