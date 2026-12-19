import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path

def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)

def parse_date(date_str: str):
    """Parse ISO date or datetime string to date object."""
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

def date_to_iso_str(d: datetime.date) -> str:
    return d.isoformat() + 'T00:00:00Z'

def extract_amount(text: str):
    """Extract first $ amount from text, return float or None."""
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except ValueError:
            return None
    return None

def make_idempotency_key(tool_name: str, *parts) -> str:
    """Deterministic SHA-256 idempotency key including tool name."""
    data = tool_name + '|' + '|'.join(str(p) for p in parts)
    return hashlib.sha256(data.encode()).hexdigest()[:32]

class Runtime:
    def __init__(self, mold_path: Path, state_path: str | None):
        self.mold_path = mold_path
        self.state_path = state_path
        self.mold = self.load_mold()
        self.state = self.load_state()
        self.counter = 0
    
    def load_mold(self):
        with open(self.mold_path, 'r') as f:
            return json.load(f)
    
    def load_state(self):
        if self.state_path and os.path.exists(self.state_path):
            try:
                with open(self.state_path, 'r') as f:
                    return json.load(f)
            except Exception as ex:
                eprint(f"[WARN] Failed to load state: {ex}")
        return {
            "processed_events": [],
            "pending_approvals": {},
            "completed_actions": {}
        }
    
    def save_state(self):
        if not self.state_path:
            return
        tmp = self.state_path + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump(self.state, f)
            os.replace(tmp, self.state_path)
        except Exception as ex:
            eprint(f"[WARN] Failed to save state: {ex}")
    
    def next_counter(self) -> int:
        self.counter += 1
        return self.counter
    
    def is_processed(self, event_id: str) -> bool:
        return event_id in self.state.get("processed_events", [])
    
    def mark_processed(self, event_id: str):
        self.state.setdefault("processed_events", []).append(event_id)
    
    def call_world(self, tool_name: str, arguments: dict, idempotency_key: str | None):
        cid = f"wc-{self.next_counter()}"
        msg = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            return {"error": "EOF"}
        try:
            resp = json.loads(line)
        except json.JSONDecodeError:
            return {"error": "Invalid JSON"}
        if "error" in resp:
            return {"error": resp["error"]}
        return resp.get("result", {})
    
    def handle_ticket_created(self, virtual_now: str, payload: dict) -> dict:
        ticket_id = payload.get("ticket_id", "")
        subject = payload.get("subject", "")
        message = payload.get("message", payload.get("description", payload.get("body", payload.get("text", ""))))
        asset_id = payload.get("asset_id", "")
        user_id = payload.get("user_id", "")
        amount_usd = payload.get("amount_usd")
        
        combined_text = f"{subject} {message}"
        
        # Structured hardware request: asset_id + user_id present, no amount
        if asset_id and user_id and amount_usd is None:
            start_date = parse_date(virtual_now)
            if not start_date:
                return {"status": "rejected", "summary": f"Invalid virtual_now date (R1) under {self.mold['version']}"}
            due_date = start_date + datetime.timedelta(days=self.mold["policy_params"]["standard_loan_duration_days"])
            due_date_str = date_to_iso_str(due_date)
            
            ikey = make_idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, due_date_str)
            result = self.call_world("assets_assign_loan", {
                "asset_id": asset_id,
                "user_id": user_id,
                "due_date": due_date_str
            }, ikey)
            
            if "error" in result:
                return {"status": "rejected", "summary": f"Loan assignment failed: {result['error']} (R1) under {self.mold['version']}"}
            
            return {"status": "handled", "summary": f"Loan assigned directly for {ticket_id} (asset={asset_id}, user={user_id}, due={due_date_str}) (R1) under {self.mold['version']}"}
        
        # Amount-based hardware request
        if amount_usd is None:
            amount_usd = extract_amount(combined_text)
        
        if amount_usd is not None and amount_usd > self.mold["policy_params"]["hardware_approval_threshold_usd"]:
            summary = f"Hardware request {ticket_id}: ${amount_usd:.2f} exceeds threshold ${self.mold['policy_params']['hardware_approval_threshold_usd']:.2f}. Approval required."
            ikey = make_idempotency_key("teamchat_request_approval", ticket_id, str(amount_usd))
            result = self.call_world("teamchat_request_approval", {
                "channel": self.mold["policy_params"]["approval_channel"],
                "summary": summary
            }, ikey)
            
            if "error" in result or "approval_id" not in result:
                return {"status": "rejected", "summary": f"Approval request failed (R1) under {self.mold['version']}"}
            
            approval_id = result["approval_id"]
            self.state.setdefault("pending_approvals", {})[approval_id] = {
                "ticket_id": ticket_id,
                "asset_id": asset_id,
                "user_id": user_id,
                "amount_usd": amount_usd,
                "start_date": virtual_now
            }
            self.save_state()
            return {"status": "deferred", "summary": f"Approval requested for {ticket_id} (${amount_usd:.2f}) via {approval_id} (R1) under {self.mold['version']}"}
        
        # Fallback: no structured request, no amount, or amount under threshold but missing asset/user
        return {"status": "rejected", "summary": f"Insufficient data for hardware request {ticket_id} (R1) under {self.mold['version']}"}
    
    def handle_approval_decided(self, virtual_now: str, payload: dict) -> dict:
        approval_id = payload.get("approval_id", "")
        approved = payload.get("approved")
        if approved is None:
            decision = payload.get("decision", "")
            approved = decision.lower() == "approved"
        
        pending = self.state.get("pending_approvals", {}).pop(approval_id, None)
        if not pending:
            return {"status": "handled", "summary": f"Approval {approval_id} not found or already processed (R2) under {self.mold['version']}"}
        
        if not approved:
            self.save_state()
            return {"status": "handled", "summary": f"Approval {approval_id} rejected for {pending.get('ticket_id', 'unknown')} (R2) under {self.mold['version']}"}
        
        asset_id = pending.get("asset_id", "")
        user_id = pending.get("user_id", "")
        start_date = parse_date(pending.get("start_date", virtual_now))
        if not start_date:
            self.save_state()
            return {"status": "rejected", "summary": f"Invalid start date for {pending.get('ticket_id', 'unknown')} (R2) under {self.mold['version']}"}
        
        due_date = start_date + datetime.timedelta(days=self.mold["policy_params"]["standard_loan_duration_days"])
        due_date_str = date_to_iso_str(due_date)
        
        ikey = make_idempotency_key("assets_assign_loan", approval_id, asset_id, user_id, due_date_str)
        result = self.call_world("assets_assign_loan", {
            "asset_id": asset_id,
            "user_id": user_id,
            "due_date": due_date_str
        }, ikey)
        
        if "error" in result:
            self.save_state()
            return {"status": "rejected", "summary": f"Loan assignment after approval failed: {result['error']} (R2) under {self.mold['version']}"}
        
        self.save_state()
        return {"status": "handled", "summary": f"Loan assigned after approval {approval_id} for {pending.get('ticket_id', 'unknown')} (asset={asset_id}, user={user_id}, due={due_date_str}) (R2) under {self.mold['version']}"}
    
    def handle_overdue_check(self, virtual_now: str) -> dict:
        result = self.call_world("loans_list_active", {}, None)
        if "error" in result:
            return {"status": "rejected", "summary": f"Failed to list active loans: {result['error']} (R3) under {self.mold['version']}"}
        
        loans = result.get("loans", [])
        if not isinstance(loans, list):
            loans = list(loans.values()) if isinstance(loans, dict) else []
        
        vnow_date = parse_date(virtual_now)
        if not vnow_date:
            return {"status": "rejected", "summary": f"Invalid virtual_now date (R3) under {self.mold['version']}"}
        
        notified = 0
        for loan in loans:
            due_str = loan.get("due_date", "")
            due_date = parse_date(due_str)
            if not due_date:
                continue
            if due_date < vnow_date:
                loan_id = loan.get("id", "")
                asset_id = loan.get("asset_id", "")
                user_id = loan.get("user_id", "")
                msg = f"Overdue loan {loan_id}: asset {asset_id} assigned to user {user_id} was due {due_str}"
                ikey = make_idempotency_key("teamchat_post", loan_id, due_str)
                post_result = self.call_world("teamchat_post", {
                    "channel": self.mold["policy_params"]["overdue_notification_channel"],
                    "message": msg
                }, ikey)
                if "error" not in post_result:
                    notified += 1
        
        return {"status": "handled", "summary": f"Overdue check completed: {notified} overdue loans notified (R3) under {self.mold['version']}"}
    
    def deliver(self, req_id: str, params: dict) -> dict:
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload", {})
        
        event_id = payload.get("event_id")
        if not event_id:
            event_id = f"evt-{kind}-{virtual_now}-{hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]}"
        
        if self.is_processed(event_id):
            return {"status": "handled", "summary": f"Duplicate event {event_id} ignored under {self.mold['version']}"}
        
        try:
            if kind == "ticket.created":
                result = self.handle_ticket_created(virtual_now, payload)
            elif kind == "approval.decided":
                result = self.handle_approval_decided(virtual_now, payload)
            elif kind == "schedule.overdue_check":
                result = self.handle_overdue_check(virtual_now)
            else:
                result = {"status": "rejected", "summary": f"Unknown event kind {kind} under {self.mold['version']}"}
        except Exception as ex:
            eprint(f"[ERROR] Handler error: {ex}")
            result = {"status": "rejected", "summary": f"Internal error: {ex} under {self.mold['version']}"}
        
        if result.get("status") in ("handled", "deferred"):
            self.mark_processed(event_id)
            self.save_state()
        
        return result

def main():
    script_dir = Path(__file__).parent
    mold_path = script_dir / "mold.json"
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    
    runtime = Runtime(mold_path, state_path)
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        
        req_id = req.get("id", "")
        method = req.get("method", "")
        
        if method == "health":
            resp = {"id": req_id, "result": {"ok": True, "version": runtime.mold["version"]}}
        elif method == "deliver":
            result = runtime.deliver(req_id, req.get("params", {}))
            resp = {"id": req_id, "result": result}
        else:
            resp = {"id": req_id, "error": f"Unknown method {method}"}
        
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
