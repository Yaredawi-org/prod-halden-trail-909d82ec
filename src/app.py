import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path

def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)

def load_mold():
    script_dir = Path(__file__).parent
    mold_path = script_dir / "mold.json"
    with mold_path.open("r", encoding="utf-8") as f:
        return json.load(f)

def load_state(state_path):
    if state_path and os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            eprint(f"[state] failed to load {state_path}: {e}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}

def save_state(state_path, state):
    if not state_path:
        return
    tmp = state_path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, separators=(',', ':'))
        os.replace(tmp, state_path)
    except Exception as e:
        eprint(f"[state] failed to save {state_path}: {e}")
        try:
            os.remove(tmp)
        except Exception:
            pass

def parse_date(val):
    if not val:
        return None
    s = str(val).strip()
    try:
        if 'T' in s:
            dt = datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.date()
        else:
            return datetime.date.fromisoformat(s)
    except Exception as e:
        eprint(f"[date] parse error for '{val}': {e}")
        return None

def days_between(start_date, end_date):
    if not start_date or not end_date:
        return None
    return (end_date - start_date).days

def extract_amount(text):
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return round(float(m.group(1).replace(',', '')), 2)
        except Exception:
            return None
    return None

def get_body_text(payload):
    for key in ("message", "description", "body", "text"):
        val = payload.get(key)
        if val:
            return str(val)
    return ""

def make_idempotency_key(tool_name, *parts):
    base = tool_name + "|" + "|".join(str(p) for p in parts)
    return hashlib.sha256(base.encode()).hexdigest()[:32]

def world_call(tool_name, arguments, idempotency_key):
    cid = f"wc-{tool_name}-{make_idempotency_key(tool_name, *arguments.values())}"
    req = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {"error": "EOF"}
    try:
        resp = json.loads(line)
    except Exception:
        return {"error": "invalid json"}
    if "error" in resp:
        return {"error": resp["error"]}
    return resp.get("result", {})

def handle_overdue_check(mold, state, virtual_now):
    policy = mold.get("policy_params", {})
    loan_days = int(policy.get("equipment_loan_period_days", 14))
    channel = policy.get("overdue_check_channel", "#it-ops")
    vnow_date = parse_date(virtual_now)
    if not vnow_date:
        return {"status": "rejected", "summary": f"Invalid virtual_now: {virtual_now}"}
    res = world_call("loans_list_active", {}, None)
    if "error" in res:
        return {"status": "rejected", "summary": f"loans_list_active failed: {res['error']}"}
    loans = []
    if isinstance(res, dict):
        for key in ("loans", "records", "items"):
            val = res.get(key)
            if isinstance(val, list):
                loans = val
                break
            elif isinstance(val, dict):
                loans = list(val.values())
                break
    overdue = []
    for loan in loans:
        start = parse_date(loan.get("loan_start_date") or loan.get("start_date") or loan.get("started_at"))
        if not start:
            continue
        if days_between(start, vnow_date) > loan_days:
            overdue.append(loan)
    if overdue:
        lines = [f"Overdue equipment loans detected ({len(overdue)}):"]
        for ln in overdue:
            asset = ln.get("asset_id", "?")
            user = ln.get("user_id", "?")
            start = ln.get("loan_start_date", "?")
            lines.append(f"  - Asset {asset} to User {user} since {start}")
        msg = "\n".join(lines)
        ikey = make_idempotency_key("teamchat_post", channel, virtual_now)
        world_call("teamchat_post", {"channel": channel, "message": msg}, ikey)
    return {"status": "handled", "summary": f"Overdue check completed ({len(overdue)} overdue) (RULE_OVERDUE_CHECK_DAILY) under {mold.get('version','v1')}"}

def handle_hardware_request(mold, state, virtual_now, payload, event_id):
    policy = mold.get("policy_params", {})
    threshold = float(policy.get("hardware_request_approval_threshold_usd", 300))
    channel = policy.get("hardware_request_approval_channel", "#it-ops")
    amount = None
    for key in ("amount", "amount_usd", "cost", "price"):
        val = payload.get(key)
        if val is not None:
            try:
                amount = round(float(val), 2)
                break
            except Exception:
                pass
    if amount is None:
        text = (payload.get("subject", "") or "") + " " + get_body_text(payload)
        amount = extract_amount(text)
    if amount is None:
        ikey = make_idempotency_key("helpdesk_reply", event_id, "amount_missing")
        world_call("helpdesk_reply", {"ticket_id": payload.get("ticket_id", ""), "message": "Please provide the hardware request amount in USD."}, ikey)
        return {"status": "deferred", "summary": f"Amount missing for hardware request (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version','v1')}"}
    if amount <= threshold:
        ikey = make_idempotency_key("helpdesk_reply", event_id, "below_threshold")
        world_call("helpdesk_reply", {"ticket_id": payload.get("ticket_id", ""), "message": f"Hardware request amount ${amount:.2f} is within the auto-approval limit (${threshold:.2f}). Proceeding."}, ikey)
        return {"status": "handled", "summary": f"Hardware request ${amount:.2f} <= ${threshold:.2f} auto-approved (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version','v1')}"}
    ticket_id = payload.get("ticket_id", "")
    requester = payload.get("requester_id", "")
    desc = payload.get("subject", "Hardware request")
    ikey = make_idempotency_key("teamchat_request_approval", ticket_id, f"{amount:.2f}")
    res = world_call("teamchat_request_approval", {"channel": channel, "title": f"Hardware Request Approval: {desc}", "amount_usd": amount, "requester_id": requester, "ticket_id": ticket_id}, ikey)
    if "error" in res or "approval_id" not in res:
        ikey = make_idempotency_key("helpdesk_reply", event_id, "approval_failed")
        world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Approval request failed: {res.get('error','unknown')}"}, ikey)
        return {"status": "rejected", "summary": f"Approval request failed for ${amount:.2f} (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version','v1')}"}
    approval_id = res["approval_id"]
    state["pending_approvals"][approval_id] = {"action": "assets_assign_loan", "ticket_id": ticket_id, "requester_id": requester, "amount": amount, "event_id": event_id}
    return {"status": "deferred", "summary": f"Approval requested for ${amount:.2f} (approval_id={approval_id}) (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version','v1')}"}

def handle_approval_decision(mold, state, virtual_now, payload, event_id):
    approval_id = payload.get("approval_id")
    if not approval_id:
        return {"status": "rejected", "summary": "Missing approval_id in approval decision"}
    approved = False
    if "approved" in payload:
        approved = bool(payload["approved"])
    elif "decision" in payload:
        approved = str(payload["decision"]).strip().lower() == "approved"
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"No pending action for approval_id={approval_id}"}
    if approved:
        action = pending["action"]
        if action == "assets_assign_loan":
            ikey = make_idempotency_key("assets_assign_loan", pending["ticket_id"], pending["requester_id"], f"{pending['amount']:.2f}")
            res = world_call("assets_assign_loan", {"asset_id": f"HW-{pending['ticket_id']}", "user_id": pending["requester_id"], "loan_start_date": virtual_now[:10]}, ikey)
            if "error" in res:
                return {"status": "rejected", "summary": f"assets_assign_loan failed: {res['error']}"}
            state["completed_actions"][f"{approval_id}:{event_id}"] = True
            return {"status": "handled", "summary": f"Hardware loan assigned after approval (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version','v1')}"}
    else:
        ticket_id = pending.get("ticket_id", "")
        ikey = make_idempotency_key("helpdesk_reply", ticket_id, "rejected")
        world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": "Hardware request was not approved."}, ikey)
        return {"status": "handled", "summary": f"Hardware request rejected via approval (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version','v1')}"}
    return {"status": "handled", "summary": f"Approval decision processed (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version','v1')}"}

def main():
    mold = load_mold()
    version = mold.get("version", "v1")
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    state = load_state(state_path)
    monotonic = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params", {})
        if method == "health":
            resp = {"id": req_id, "result": {"ok": True, "version": version}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        if method != "deliver":
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload", {}) or {}
        event_id = payload.get("event_id") or f"evt-{monotonic}"
        monotonic += 1
        if event_id in state["processed_events"]:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        result = {"status": "rejected", "summary": "No handler"}
        try:
            if kind == "schedule.overdue_check":
                result = handle_overdue_check(mold, state, virtual_now)
            elif kind == "ticket.created":
                subject = (payload.get("subject", "") or "").lower()
                body = get_body_text(payload).lower()
                text = subject + " " + body
                if "hardware" in text and ("request" in text or "order" in text or "purchase" in text):
                    result = handle_hardware_request(mold, state, virtual_now, payload, event_id)
                else:
                    result = {"status": "handled", "summary": f"Ticket created, no matching rule (RULE_HARDWARE_REQUEST_APPROVAL) under {version}"}
            elif kind in ("approval.granted", "approval.denied", "approval.decided"):
                result = handle_approval_decision(mold, state, virtual_now, payload, event_id)
            else:
                result = {"status": "rejected", "summary": f"Unsupported event kind: {kind}"}
        except Exception as e:
            eprint(f"[handler] error: {e}")
            result = {"status": "rejected", "summary": f"Handler error: {e}"}
        if result.get("status") in ("handled", "deferred"):
            state["processed_events"].append(event_id)
        save_state(state_path, state)
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
