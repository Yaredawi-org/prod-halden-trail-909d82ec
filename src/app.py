import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path

def log_debug(msg: str) -> None:
    sys.stderr.write(f"[DEBUG] {msg}\n")
    sys.stderr.flush()

def log_error(msg: str) -> None:
    sys.stderr.write(f"[ERROR] {msg}\n")
    sys.stderr.flush()

class StateStore:
    def __init__(self, path: str | None):
        self.path = Path(path) if path else None
        self.data = {"processed_events": [], "pending_approvals": {}, "completed_actions": []}
        self._load()
    
    def _load(self) -> None:
        if self.path and self.path.exists():
            try:
                with self.path.open("r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    self.data["processed_events"] = loaded.get("processed_events", [])
                    self.data["pending_approvals"] = loaded.get("pending_approvals", {})
                    self.data["completed_actions"] = loaded.get("completed_actions", [])
            except Exception as e:
                log_error(f"Failed to load state from {self.path}: {e}")
    
    def save(self) -> None:
        if not self.path:
            return
        try:
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(self.data, f, separators=(',', ':'))
            tmp.replace(self.path)
        except Exception as e:
            log_error(f"Failed to save state to {self.path}: {e}")
    
    def is_processed(self, event_id: str) -> bool:
        return event_id in self.data["processed_events"]
    
    def mark_processed(self, event_id: str) -> None:
        if event_id not in self.data["processed_events"]:
            self.data["processed_events"].append(event_id)
    
    def add_pending_approval(self, approval_id: str, action: dict) -> None:
        self.data["pending_approvals"][approval_id] = action
    
    def get_pending_approval(self, approval_id: str) -> dict | None:
        return self.data["pending_approvals"].get(approval_id)
    
    def remove_pending_approval(self, approval_id: str) -> None:
        self.data["pending_approvals"].pop(approval_id, None)
    
    def add_completed_action(self, action: dict) -> None:
        self.data["completed_actions"].append(action)
    
    def get_completed_actions(self) -> list:
        return self.data["completed_actions"]

def parse_date(date_str: str) -> datetime.date | None:
    if not date_str:
        return None
    try:
        if 'T' in date_str:
            dt = datetime.datetime.fromisoformat(date_str.replace('Z', '+00:00'))
            return dt.date()
        else:
            return datetime.date.fromisoformat(date_str)
    except Exception as e:
        log_error(f"Failed to parse date '{date_str}': {e}")
        return None
def extract_amount(text: str) -> float | None:
    if not text:
        return None
    match = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if match:
        try:
            return float(match.group(1).replace(',', ''))
        except ValueError:
            pass
    return None
def make_idempotency_key(tool_name: str, *parts: str) -> str:
    content = tool_name + "|" + "|".join(parts)
    return hashlib.sha256(content.encode()).hexdigest()[:32]

def call_world(tool_name: str, arguments: dict, idempotency_key: str | None) -> dict | None:
    cid = make_idempotency_key("call", tool_name, idempotency_key or "")
    msg = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(msg, separators=(',', ':')) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        log_error("No response from world.call")
        return None
    try:
        resp = json.loads(line)
        if "error" in resp:
            log_error(f"World call error: {resp['error']}")
            return None
        return resp.get("result")
    except json.JSONDecodeError as e:
        log_error(f"Invalid JSON from world.call: {e}")
        return None

def handle_ticket_created(payload: dict, virtual_now: str, policy: dict, state: StateStore, mold_version: str) -> tuple[str, str]:
    ticket_id = payload.get("ticket_id", "")
    subject = payload.get("subject", "")
    body = payload.get("message", payload.get("description", payload.get("body", payload.get("text", ""))))
    asset_id = payload.get("asset_id", "")
    user_id = payload.get("user_id", "")
    amount_usd = payload.get("amount_usd")
    
    if amount_usd is None:
        amount_usd = extract_amount(subject + " " + body)
    
    threshold = policy.get("hardware_approval_threshold_usd", 300)
    loan_days = policy.get("standard_loan_duration_days", 14)
    approval_channel = policy.get("approval_channel", "#it-ops")
    
    vdate = parse_date(virtual_now)
    if not vdate:
        return "rejected", f"Invalid virtual_now date (R1) under {mold_version}"
    due_date = datetime.datetime.combine(vdate + datetime.timedelta(days=loan_days), datetime.time(0, 0, 0), tzinfo=datetime.timezone.utc).isoformat().replace('+00:00', 'Z')
    
    if amount_usd is not None and amount_usd > threshold:
        summary = f"Hardware request {ticket_id} amount ${amount_usd:.2f} exceeds threshold ${threshold:.2f}"
        approval_id = make_idempotency_key("approval", ticket_id, str(amount_usd))
        result = call_world("teamchat_request_approval", {"channel": approval_channel, "summary": summary}, approval_id)
        if not result or "approval_id" not in result:
            return "rejected", f"Failed to request approval for {ticket_id} (R1) under {mold_version}"
        state.add_pending_approval(result["approval_id"], {"type": "assign_loan", "ticket_id": ticket_id, "asset_id": asset_id, "user_id": user_id, "due_date": due_date, "amount_usd": amount_usd})
        return "deferred", f"Approval requested for {ticket_id} (${amount_usd:.2f} > ${threshold:.2f}) (R1) under {mold_version}"
    else:
        if not asset_id or not user_id:
            return "rejected", f"Missing asset_id or user_id for direct loan assignment (R1) under {mold_version}"
        idem_key = make_idempotency_key("assets_assign_loan", asset_id, user_id, due_date)
        result = call_world("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id, "due_date": due_date}, idem_key)
        if not result:
            return "rejected", f"Failed to assign loan for {ticket_id} (R1) under {mold_version}"
        state.add_completed_action({"type": "assign_loan", "ticket_id": ticket_id, "asset_id": asset_id, "user_id": user_id, "due_date": due_date})
        return "handled", f"Loan assigned directly for {ticket_id} (asset={asset_id}, user={user_id}, due={due_date}) (R1) under {mold_version}"

def handle_approval_decided(payload: dict, virtual_now: str, policy: dict, state: StateStore, mold_version: str) -> tuple[str, str]:
    approval_id = payload.get("approval_id", "")
    approved = payload.get("approved")
    if approved is None:
        decision = payload.get("decision", "")
        approved = decision.lower() == "approved"
    
    pending = state.get_pending_approval(approval_id)
    if not pending:
        return "handled", f"No pending approval found for {approval_id} (R2) under {mold_version}"
    
    state.remove_pending_approval(approval_id)
    
    if not approved:
        return "handled", f"Approval {approval_id} rejected, loan not assigned (R2) under {mold_version}"
    
    if pending.get("type") != "assign_loan":
        return "rejected", f"Unknown pending action type for {approval_id} (R2) under {mold_version}"
    
    asset_id = pending.get("asset_id", "")
    user_id = pending.get("user_id", "")
    due_date = pending.get("due_date", "")
    ticket_id = pending.get("ticket_id", "")
    
    if not asset_id or not user_id or not due_date:
        return "rejected", f"Missing required fields in pending approval {approval_id} (R2) under {mold_version}"
    
    idem_key = make_idempotency_key("assets_assign_loan", asset_id, user_id, due_date)
    result = call_world("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id, "due_date": due_date}, idem_key)
    if not result:
        return "rejected", f"Failed to assign loan after approval {approval_id} (R2) under {mold_version}"
    
    state.add_completed_action({"type": "assign_loan", "ticket_id": ticket_id, "asset_id": asset_id, "user_id": user_id, "due_date": due_date})
    return "handled", f"Loan assigned after approval {approval_id} for {ticket_id} (asset={asset_id}, user={user_id}, due={due_date}) (R2) under {mold_version}"

def handle_overdue_check(payload: dict, virtual_now: str, policy: dict, state: StateStore, mold_version: str) -> tuple[str, str]:
    vdate = parse_date(virtual_now)
    if not vdate:
        return "rejected", f"Invalid virtual_now date for overdue check (R3) under {mold_version}"
    
    result = call_world("loans_list_active", {}, None)
    if not result:
        return "rejected", f"Failed to list active loans (R3) under {mold_version}"
    
    loans = result.get("loans", [])
    if not isinstance(loans, list):
        loans = list(loans.values()) if isinstance(loans, dict) else []
    
    overdue_count = 0
    channel = policy.get("overdue_notification_channel", "#it-ops")
    
    for loan in loans:
        due_str = loan.get("due_date", "")
        due_date = parse_date(due_str)
        if not due_date:
            continue
        if due_date < vdate:
            loan_id = loan.get("id", "")
            asset_id = loan.get("asset_id", "")
            user_id = loan.get("user_id", "")
            msg = f"Overdue loan {loan_id}: asset={asset_id}, user={user_id}, due={due_str}"
            idem_key = make_idempotency_key("teamchat_post", loan_id, due_str)
            call_world("teamchat_post", {"channel": channel, "message": msg}, idem_key)
            overdue_count += 1
    
    return "handled", f"Overdue check completed: {overdue_count} overdue loans notified (R3) under {mold_version}"

def main() -> None:
    script_dir = Path(__file__).parent
    mold_path = script_dir / "mold.json"
    try:
        with mold_path.open("r", encoding="utf-8") as f:
            mold = json.load(f)
    except Exception as e:
        log_error(f"Failed to load mold.json: {e}")
        sys.exit(1)
    
    mold_version = mold.get("version", "v1")
    policy = mold.get("policy_params", {})
    event_kinds = mold.get("event_kinds", [])
    
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    state = StateStore(state_path)
    
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        
        req_id = req.get("id", "")
        method = req.get("method", "")
        params = req.get("params", {})
        
        if method == "health":
            resp = {"id": req_id, "result": {"ok": True, "version": mold_version}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        if method != "deliver":
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method} under {mold_version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload", {})
        
        event_id = payload.get("event_id")
        if not event_id:
            event_id = make_idempotency_key("event", kind, virtual_now, json.dumps(payload, sort_keys=True))
        
        if state.is_processed(event_id):
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored under {mold_version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        try:
            if kind == "ticket.created":
                status, summary = handle_ticket_created(payload, virtual_now, policy, state, mold_version)
            elif kind == "approval.decided":
                status, summary = handle_approval_decided(payload, virtual_now, policy, state, mold_version)
            elif kind == "schedule.overdue_check":
                status, summary = handle_overdue_check(payload, virtual_now, policy, state, mold_version)
            else:
                status, summary = "rejected", f"Unsupported event kind {kind} under {mold_version}"
        except Exception as e:
            log_error(f"Handler error for {kind}: {e}")
            status, summary = "rejected", f"Internal error handling {kind} (R?) under {mold_version}"
        
        if status in ("handled", "deferred"):
            state.mark_processed(event_id)
            state.save()
        
        resp = {"id": req_id, "result": {"status": status, "summary": summary}}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
