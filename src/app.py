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
    s = date_str.strip()
    try:
        if len(s) >= 10 and s[4] == '-' and s[7] == '-':
            return datetime.date(int(s[0:4]), int(s[5:7]), int(s[8:10]))
    except Exception as e:
        eprint(f"[date parse error] {date_str}: {e}")
    try:
        dt = datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))
        return dt.date()
    except Exception as e:
        eprint(f"[date parse error] {date_str}: {e}")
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
    for key in ("amount", "amount_usd", "value", "cost", "price"):
        val = payload.get(key)
        if val is not None:
            try:
                return float(val)
            except (ValueError, TypeError):
                pass
    return None


def get_text_fields(payload: Dict[str, Any]) -> str:
    parts = []
    for key in ("subject", "message", "description", "body", "text", "title"):
        val = payload.get(key)
        if val:
            parts.append(str(val))
    return " ".join(parts)


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    raw = tool_name + "|" + "|".join(parts)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    cid = make_idempotency_key("call", tool_name, idempotency_key or "")
    msg = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world.call response"
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as e:
        return None, f"Invalid JSON from world.call: {e}"
    if "error" in resp:
        return None, resp["error"]
    return resp.get("result"), None


def world_call_read(tool_name: str, arguments: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    return world_call(tool_name, arguments, None)


def load_state(state_path: Optional[str]) -> Dict[str, Any]:
    if state_path and os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            eprint(f"[state load error] {e}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def save_state(state: Dict[str, Any], state_path: Optional[str]) -> None:
    if not state_path:
        return
    tmp = state_path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, state_path)
    except Exception as e:
        eprint(f"[state save error] {e}")
        try:
            os.remove(tmp)
        except Exception:
            pass


def is_event_processed(state: Dict[str, Any], event_id: str) -> bool:
    return event_id in state.get("processed_events", [])


def mark_event_processed(state: Dict[str, Any], event_id: str) -> None:
    if "processed_events" not in state:
        state["processed_events"] = []
    if event_id not in state["processed_events"]:
        state["processed_events"].append(event_id)


def handle_ticket_created(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str, List[str]]:
    policy = mold.get("policy_params", {})
    threshold = policy.get("hardware_request_approval_threshold_usd", 300)
    approval_channel = policy.get("approval_channel", "#it-ops")
    standard_duration = policy.get("standard_loan_duration_days", 14)
    
    ticket_id = payload.get("ticket_id") or payload.get("id") or ""
    subject = payload.get("subject", "")
    text = get_text_fields(payload)
    
    amount = get_amount_from_payload(payload)
    if amount is None:
        amount = extract_amount(text)
    
    asset_id = payload.get("asset_id") or payload.get("asset") or ""
    user_id = payload.get("user_id") or payload.get("requester_id") or payload.get("user") or ""
    
    is_hardware = any(kw in text.lower() for kw in ("hardware", "laptop", "monitor", "equipment", "device", "asset"))
    is_refund = any(kw in text.lower() for kw in ("refund", "reimburse", "return"))
    
    applied_rules = []
    
    if is_refund and not is_hardware:
        applied_rules.append("refund_ticket_auto_resolve")
        loan_resp, err = world_call_read("loans_list_active", {})
        if err:
            eprint(f"[refund] loans_list_active error: {err}")
            return "rejected", f"Failed to list loans for refund ticket {ticket_id} (R4) under {mold.get('version', 'v1')}", applied_rules
        
        loans = []
        if loan_resp:
            if isinstance(loan_resp, dict):
                for key in ("loans", "records", "items"):
                    val = loan_resp.get(key)
                    if isinstance(val, list):
                        loans = val
                        break
                if not loans and loan_resp:
                    loans = list(loan_resp.values())
            elif isinstance(loan_resp, list):
                loans = loan_resp
        
        matching_loan = None
        for loan in loans:
            if loan.get("asset_id") == asset_id:
                matching_loan = loan
                break
        
        if matching_loan:
            loan_duration = matching_loan.get("loan_duration_days", 0)
            due_date_str = matching_loan.get("due_date", "")
            due_date = parse_date_flexible(due_date_str)
            vnow_date = parse_date_flexible(virtual_now)
            
            if loan_duration <= standard_duration and due_date and vnow_date and due_date >= vnow_date:
                ik_status = make_idempotency_key("helpdesk_set_status", ticket_id, "resolved")
                _, err = world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "resolved"}, ik_status)
                if err:
                    eprint(f"[refund] helpdesk_set_status error: {err}")
                    return "rejected", f"Failed to set status for refund ticket {ticket_id} (R4) under {mold.get('version', 'v1')}", applied_rules
                
                ik_reply = make_idempotency_key("helpdesk_reply", ticket_id, "auto-approved")
                _, err = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Refund request auto-approved: loan {matching_loan.get('id', '')} is within standard duration and not overdue."}, ik_reply)
                if err:
                    eprint(f"[refund] helpdesk_reply error: {err}")
                
                return "handled", f"Refund ticket {ticket_id} auto-approved and resolved (R4) under {mold.get('version', 'v1')}", applied_rules
            else:
                summary = f"Refund exception review for ticket {ticket_id} (asset {asset_id})"
                ik_approval = make_idempotency_key("teamchat_request_approval", ticket_id, "refund-exception")
                resp, err = world_call("teamchat_request_approval", {"channel": approval_channel, "summary": summary}, ik_approval)
                if err or not resp or "approval_id" not in resp:
                    eprint(f"[refund] teamchat_request_approval error: {err}")
                    return "rejected", f"Failed to request approval for refund exception {ticket_id} (R4) under {mold.get('version', 'v1')}", applied_rules
                
                approval_id = resp["approval_id"]
                state.setdefault("pending_approvals", {})[approval_id] = {
                    "type": "refund_exception",
                    "ticket_id": ticket_id,
                    "asset_id": asset_id,
                    "user_id": user_id,
                    "virtual_now": virtual_now
                }
                return "deferred", f"Refund exception approval requested for {ticket_id} via {approval_id} (R4) under {mold.get('version', 'v1')}", applied_rules
        else:
            summary = f"Refund exception review for ticket {ticket_id} (asset {asset_id}) - no matching loan"
            ik_approval = make_idempotency_key("teamchat_request_approval", ticket_id, "refund-exception-no-loan")
            resp, err = world_call("teamchat_request_approval", {"channel": approval_channel, "summary": summary}, ik_approval)
            if err or not resp or "approval_id" not in resp:
                eprint(f"[refund] teamchat_request_approval error: {err}")
                return "rejected", f"Failed to request approval for refund exception {ticket_id} (R4) under {mold.get('version', 'v1')}", applied_rules
            
            approval_id = resp["approval_id"]
            state.setdefault("pending_approvals", {})[approval_id] = {
                "type": "refund_exception",
                "ticket_id": ticket_id,
                "asset_id": asset_id,
                "user_id": user_id,
                "virtual_now": virtual_now
            }
            return "deferred", f"Refund exception approval requested for {ticket_id} via {approval_id} (R4) under {mold.get('version', 'v1')}", applied_rules
    
    if is_hardware and amount is not None and amount > threshold:
        applied_rules.append("hw_request_approval_routing")
        summary = f"Hardware request approval: ticket {ticket_id}, amount ${amount:.2f}"
        ik_approval = make_idempotency_key("teamchat_request_approval", ticket_id, f"hw-{amount:.2f}")
        resp, err = world_call("teamchat_request_approval", {"channel": approval_channel, "summary": summary}, ik_approval)
        if err or not resp or "approval_id" not in resp:
            eprint(f"[hw_routing] teamchat_request_approval error: {err}")
            return "rejected", f"Failed to request approval for hardware request {ticket_id} (R1) under {mold.get('version', 'v1')}", applied_rules
        
        approval_id = resp["approval_id"]
        ik_note = make_idempotency_key("helpdesk_note", ticket_id, f"approval-{approval_id}")
        _, err = world_call("helpdesk_note", {"ticket_id": ticket_id, "note": f"Approval requested via {approval_id} for amount ${amount:.2f}"}, ik_note)
        if err:
            eprint(f"[hw_routing] helpdesk_note error: {err}")
        
        state.setdefault("pending_approvals", {})[approval_id] = {
            "type": "hardware_request",
            "ticket_id": ticket_id,
            "asset_id": asset_id,
            "user_id": user_id,
            "amount": amount,
            "virtual_now": virtual_now
        }
        return "deferred", f"Approval requested for {ticket_id} (${amount:.2f}) via {approval_id} (R1) under {mold.get('version', 'v1')}", applied_rules
    
    if is_hardware and (amount is None or amount <= threshold):
        applied_rules.append("hw_request_provisioning")
        if not asset_id or not user_id:
            return "rejected", f"Hardware request {ticket_id} missing asset_id or user_id (R1) under {mold.get('version', 'v1')}", applied_rules
        
        vnow_date = parse_date_flexible(virtual_now)
        if not vnow_date:
            return "rejected", f"Invalid virtual_now for hardware request {ticket_id} (R1) under {mold.get('version', 'v1')}", applied_rules
        due_date = vnow_date + datetime.timedelta(days=standard_duration)
        due_date_str = due_date.isoformat() + "T00:00:00Z"
        
        ik_loan = make_idempotency_key("assets_assign_loan", asset_id, user_id, due_date_str)
        _, err = world_call("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id, "due_date": due_date_str}, ik_loan)
        if err:
            eprint(f"[hw_provision] assets_assign_loan error: {err}")
            return "rejected", f"Failed to assign loan for {ticket_id} (R1) under {mold.get('version', 'v1')}", applied_rules
        
        ik_status = make_idempotency_key("helpdesk_set_status", ticket_id, "provisioned")
        _, err = world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "provisioned"}, ik_status)
        if err:
            eprint(f"[hw_provision] helpdesk_set_status error: {err}")
        
        ik_reply = make_idempotency_key("helpdesk_reply", ticket_id, "provisioned")
        _, err = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Hardware request auto-approved and provisioned. Asset {asset_id} loaned to {user_id} until {due_date_str}."}, ik_reply)
        if err:
            eprint(f"[hw_provision] helpdesk_reply error: {err}")
        
        return "handled", f"Hardware request {ticket_id} auto-approved and provisioned (R1) under {mold.get('version', 'v1')}", applied_rules
    
    return "handled", f"Ticket {ticket_id} processed (no matching rule) under {mold.get('version', 'v1')}", applied_rules


def handle_approval_decided(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str, List[str]]:
    approval_id = payload.get("approval_id") or payload.get("id") or ""
    approved = payload.get("approved")
    if approved is None:
        decision = payload.get("decision", "")
        if isinstance(decision, str):
            approved = decision.lower() == "approved"
    
    if not approval_id:
        return "rejected", "Approval decision missing approval_id", []
    
    pending = state.get("pending_approvals", {}).get(approval_id)
    if not pending:
        return "handled", f"Approval {approval_id} not found or already processed", []
    
    if is_event_processed(state, f"approval-{approval_id}"):
        return "handled", f"Approval {approval_id} already processed", []
    
    applied_rules = []
    
    if not approved:
        applied_rules.append("hw_request_provisioning")
        ticket_id = pending.get("ticket_id", "")
        if ticket_id:
            ik_status = make_idempotency_key("helpdesk_set_status", ticket_id, "rejected")
            _, err = world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "rejected"}, ik_status)
            if err:
                eprint(f"[approval_reject] helpdesk_set_status error: {err}")
            ik_reply = make_idempotency_key("helpdesk_reply", ticket_id, "rejected")
            _, err = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": "Hardware request was not approved."}, ik_reply)
            if err:
                eprint(f"[approval_reject] helpdesk_reply error: {err}")
        del state["pending_approvals"][approval_id]
        mark_event_processed(state, f"approval-{approval_id}")
        return "handled", f"Hardware request {ticket_id} rejected via approval {approval_id} (R2) under {mold.get('version', 'v1')}", applied_rules
    
    ptype = pending.get("type")
    if ptype == "hardware_request":
        applied_rules.append("hw_request_provisioning")
        ticket_id = pending.get("ticket_id", "")
        asset_id = pending.get("asset_id", "")
        user_id = pending.get("user_id", "")
        standard_duration = mold.get("policy_params", {}).get("standard_loan_duration_days", 14)
        
        if not asset_id or not user_id:
            del state["pending_approvals"][approval_id]
            mark_event_processed(state, f"approval-{approval_id}")
            return "rejected", f"Approval {approval_id} missing asset_id or user_id (R2) under {mold.get('version', 'v1')}", applied_rules
        
        vnow_date = parse_date_flexible(virtual_now)
        if not vnow_date:
            del state["pending_approvals"][approval_id]
            mark_event_processed(state, f"approval-{approval_id}")
            return "rejected", f"Invalid virtual_now for approval {approval_id} (R2) under {mold.get('version', 'v1')}", applied_rules
        due_date = vnow_date + datetime.timedelta(days=standard_duration)
        due_date_str = due_date.isoformat() + "T00:00:00Z"
        
        ik_loan = make_idempotency_key("assets_assign_loan", asset_id, user_id, due_date_str)
        _, err = world_call("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id, "due_date": due_date_str}, ik_loan)
        if err:
            eprint(f"[approval_provision] assets_assign_loan error: {err}")
            del state["pending_approvals"][approval_id]
            mark_event_processed(state, f"approval-{approval_id}")
            return "rejected", f"Failed to assign loan for approval {approval_id} (R2) under {mold.get('version', 'v1')}", applied_rules
        
        if ticket_id:
            ik_status = make_idempotency_key("helpdesk_set_status", ticket_id, "provisioned")
            _, err = world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "provisioned"}, ik_status)
            if err:
                eprint(f"[approval_provision] helpdesk_set_status error: {err}")
            ik_reply = make_idempotency_key("helpdesk_reply", ticket_id, "provisioned")
            _, err = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Hardware request approved and provisioned. Asset {asset_id} loaned to {user_id} until {due_date_str}."}, ik_reply)
            if err:
                eprint(f"[approval_provision] helpdesk_reply error: {err}")
        
        del state["pending_approvals"][approval_id]
        mark_event_processed(state, f"approval-{approval_id}")
        return "handled", f"Hardware request {ticket_id} approved and provisioned via {approval_id} (R2) under {mold.get('version', 'v1')}", applied_rules
    
    elif ptype == "refund_exception":
        applied_rules.append("refund_ticket_auto_resolve")
        ticket_id = pending.get("ticket_id", "")
        if ticket_id:
            ik_status = make_idempotency_key("helpdesk_set_status", ticket_id, "resolved")
            _, err = world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "resolved"}, ik_status)
            if err:
                eprint(f"[refund_approval] helpdesk_set_status error: {err}")
            ik_reply = make_idempotency_key("helpdesk_reply", ticket_id, "exception-approved")
            _, err = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": "Refund exception approved and resolved."}, ik_reply)
            if err:
                eprint(f"[refund_approval] helpdesk_reply error: {err}")
        del state["pending_approvals"][approval_id]
        mark_event_processed(state, f"approval-{approval_id}")
        return "handled", f"Refund exception for {ticket_id} approved via {approval_id} (R4) under {mold.get('version', 'v1')}", applied_rules
    
    del state["pending_approvals"][approval_id]
    mark_event_processed(state, f"approval-{approval_id}")
    return "handled", f"Approval {approval_id} processed (unknown type) under {mold.get('version', 'v1')}", applied_rules


def handle_schedule_overdue_check(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str, List[str]]:
    policy = mold.get("policy_params", {})
    overdue_channel = policy.get("overdue_check_channel", "#it-ops")
    
    applied_rules = ["daily_overdue_flagging"]
    
    loan_resp, err = world_call_read("loans_list_active", {})
    if err:
        eprint(f"[overdue] loans_list_active error: {err}")
        return "rejected", f"Failed to list active loans (R3) under {mold.get('version', 'v1')}", applied_rules
    
    loans = []
    if loan_resp:
        if isinstance(loan_resp, dict):
            for key in ("loans", "records", "items"):
                val = loan_resp.get(key)
                if isinstance(val, list):
                    loans = val
                    break
            if not loans and loan_resp:
                loans = list(loan_resp.values())
        elif isinstance(loan_resp, list):
            loans = loan_resp
    
    vnow_date = parse_date_flexible(virtual_now)
    if not vnow_date:
        return "rejected", f"Invalid virtual_now for overdue check (R3) under {mold.get('version', 'v1')}", applied_rules
    
    overdue_count = 0
    for loan in loans:
        due_date_str = loan.get("due_date", "")
        due_date = parse_date_flexible(due_date_str)
        if due_date and due_date < vnow_date:
            overdue_count += 1
            asset_id = loan.get("asset_id", "")
            user_id = loan.get("user_id", "")
            loan_id = loan.get("id", "")
            msg = f"Overdue loan: {loan_id} (asset {asset_id}, user {user_id}, due {due_date_str})"
            ik_post = make_idempotency_key("teamchat_post", loan_id, due_date_str)
            _, err = world_call("teamchat_post", {"channel": overdue_channel, "message": msg}, ik_post)
            if err:
                eprint(f"[overdue] teamchat_post error: {err}")
            
            ticket_id = loan.get("ticket_id")
            if ticket_id:
                ik_note = make_idempotency_key("helpdesk_note", ticket_id, f"overdue-{loan_id}")
                _, err = world_call("helpdesk_note", {"ticket_id": ticket_id, "note": f"Loan {loan_id} is overdue (due {due_date_str})"}, ik_note)
                if err:
                    eprint(f"[overdue] helpdesk_note error: {err}")
    
    return "handled", f"Overdue check completed: {overdue_count} overdue loans flagged (R3) under {mold.get('version', 'v1')}", applied_rules


def main() -> int:
    mold = load_mold()
    version = mold.get("version", "v1")
    
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    state = load_state(state_path)
    
    eprint(f"[init] Halden Trail policy engine v{version} started, state_path={state_path or 'memory'}")
    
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
            eprint(f"[json error] {e}")
            continue
        
        req_id = req.get("id", "")
        method = req.get("method", "")
        params = req.get("params", {}) or {}
        
        if method == "health":
            resp = {"id": req_id, "result": {"ok": True, "version": version}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        
        if method != "deliver":
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method}"}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload", {}) or {}
        
        event_id = payload.get("event_id") or req_id or f"evt-{hashlib.sha256(line.encode()).hexdigest()[:12]}"
        
        if is_event_processed(state, event_id):
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored under {version}"}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        
        try:
            if kind == "ticket.created":
                status, summary, applied = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == "approval.decided":
                status, summary, applied = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == "schedule.overdue_check":
                status, summary, applied = handle_schedule_overdue_check(payload, virtual_now, mold, state)
            else:
                status, summary, applied = "rejected", f"Unknown event kind {kind}", []
        except Exception as e:
            eprint(f"[handler error] {e}")
            status, summary, applied = "rejected", f"Handler error: {e}", []
        
        if status in ("handled", "deferred"):
            mark_event_processed(state, event_id)
        
        save_state(state, state_path)
        
        rule_str = ", ".join(applied) if applied else "none"
        resp = {"id": req_id, "result": {"status": status, "summary": f"{summary} [{rule_str}]"}}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
    
    return 0


if __name__ == "__main__":
    sys.exit(main())
