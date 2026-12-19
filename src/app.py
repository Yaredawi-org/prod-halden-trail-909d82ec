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


def parse_date(s: str) -> Optional[datetime.date]:
    if not s:
        return None
    s = s.strip()
    try:
        if "T" in s:
            dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt.date()
        else:
            return datetime.date.fromisoformat(s)
    except Exception as ex:
        eprint(f"[date-parse-error] {s}: {ex}")
        return None


def days_between(start: datetime.date, end: datetime.date) -> int:
    return (end - start).days


def extract_amount(text: str) -> Optional[float]:
    if not text:
        return None
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text)
    if m:
        try:
            return float(m.group(1).replace(",", ""))
        except ValueError:
            return None
    return None


def get_amount(payload: Dict[str, Any], subject: str, body: str) -> Optional[float]:
    for key in ("amount", "amount_usd", "value", "cost", "price"):
        v = payload.get(key)
        if v is not None:
            try:
                return float(v)
            except (ValueError, TypeError):
                pass
    combined = f"{subject or ''} {body or ''}"
    return extract_amount(combined)


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    data = "|".join([tool_name] + list(parts))
    return hashlib.sha256(data.encode()).hexdigest()[:32]


class Runtime:
    def __init__(self, mold: Dict[str, Any]):
        self.mold = mold
        self.version = mold.get("version", "v1")
        self.policy = mold.get("policy_params", {})
        self.loan_duration_days = int(self.policy.get("loan_duration_days", 14))
        self.hardware_threshold = float(self.policy.get("hardware_approval_threshold_usd", 300))
        self.approval_channel = self.policy.get("approval_channel", "#it-ops")
        self.idempotency_required = bool(self.policy.get("idempotency_key_required", True))
        self.event_kinds = set(mold.get("event_kinds", []))
        self.services = {s["name"]: s for s in mold.get("services", [])}
        self.rules = {r["rule_id"]: r for r in mold.get("rules", [])}
        self.state_path = os.environ.get("RUNTIME_STATE_PATH")
        self.processed_events: set = set()
        self.pending_approvals: Dict[str, Dict[str, Any]] = {}
        self.completed_actions: Dict[str, Any] = {}
        self.monotonic_counter = 0
        self._load_state()

    def _load_state(self):
        if not self.state_path:
            return
        path = Path(self.state_path)
        if path.exists():
            try:
                with path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
                self.processed_events = set(data.get("processed_events", []))
                self.pending_approvals = data.get("pending_approvals", {})
                self.completed_actions = data.get("completed_actions", {})
                self.monotonic_counter = data.get("monotonic_counter", 0)
            except Exception as ex:
                eprint(f"[state-load-error] {ex}")

    def _save_state(self):
        if not self.state_path:
            return
        path = Path(self.state_path)
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as f:
                json.dump({
                    "processed_events": list(self.processed_events),
                    "pending_approvals": self.pending_approvals,
                    "completed_actions": self.completed_actions,
                    "monotonic_counter": self.monotonic_counter,
                }, f)
            tmp.replace(path)
        except Exception as ex:
            eprint(f"[state-save-error] {ex}")

    def next_monotonic(self) -> int:
        self.monotonic_counter += 1
        return self.monotonic_counter

    def call_world(self, tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        if tool_name not in self.services:
            return None, f"unknown tool: {tool_name}"
        cid = f"wc-{self.next_monotonic()}"
        req = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments}}
        if idempotency_key is not None:
            req["params"]["idempotency_key"] = idempotency_key
        sys.stdout.write(json.dumps(req) + "\n")
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            return None, "EOF reading world response"
        try:
            resp = json.loads(line)
        except json.JSONDecodeError as ex:
            return None, f"invalid JSON from world: {ex}"
        if "error" in resp:
            return None, resp["error"]
        return resp.get("result"), None

    def handle_schedule_overdue_check(self, virtual_now: str, event_id: str) -> Dict[str, Any]:
        vdate = parse_date(virtual_now)
        if vdate is None:
            return {"status": "rejected", "summary": f"Invalid virtual_now: {virtual_now} under {self.version}"}
        result, err = self.call_world("loans_list_active", {}, None)
        if err:
            return {"status": "rejected", "summary": f"loans_list_active failed: {err} under {self.version}"}
        loans = []
        if isinstance(result, dict):
            for key in ("records", "items", "loans", "data"):
                if key in result and isinstance(result[key], list):
                    loans = result[key]
                    break
            if not loans:
                for v in result.values():
                    if isinstance(v, list):
                        loans = v
                        break
        elif isinstance(result, list):
            loans = result
        overdue_count = 0
        for loan in loans:
            if not isinstance(loan, dict):
                continue
            loan_id = loan.get("loan_id") or loan.get("id")
            start_str = loan.get("start_date") or loan.get("loan_start_date") or loan.get("created_at")
            if not loan_id or not start_str:
                continue
            start_date = parse_date(start_str)
            if start_date is None:
                continue
            age = days_between(start_date, vdate)
            if age > self.loan_duration_days:
                overdue_count += 1
                msg = f"OVERDUE LOAN: {loan_id} (age {age} days, limit {self.loan_duration_days})"
                ikey = make_idempotency_key("teamchat_post", "overdue", loan_id, virtual_now)
                self.call_world("teamchat_post", {"channel": self.approval_channel, "message": msg}, ikey)
        if overdue_count == 0:
            msg = f"No overdue loans found (checked {len(loans)} active loans) under {self.version}"
            ikey = make_idempotency_key("teamchat_post", "overdue", "none", virtual_now)
            self.call_world("teamchat_post", {"channel": self.approval_channel, "message": msg}, ikey)
            return {"status": "handled", "summary": f"No overdue loans found under {self.version}"}
        return {"status": "handled", "summary": f"Posted {overdue_count} overdue loan(s) to {self.approval_channel} (RULE-001) under {self.version}"}

    def handle_hardware_request(self, payload: Dict[str, Any], virtual_now: str, event_id: str) -> Dict[str, Any]:
        subject = payload.get("subject", "")
        body = payload.get("body") or payload.get("message") or payload.get("description") or payload.get("text", "")
        amount = get_amount(payload, subject, body)
        if amount is None:
            return {"status": "rejected", "summary": f"Missing amount for hardware request under {self.version}"}
        if amount <= self.hardware_threshold:
            asset_id = payload.get("asset_id") or payload.get("hardware_id")
            user_id = payload.get("user_id") or payload.get("requester_id")
            if not asset_id or not user_id:
                return {"status": "rejected", "summary": f"Missing asset_id or user_id for hardware request under {self.version}"}
            ikey = make_idempotency_key("assets_assign_loan", asset_id, user_id, str(amount), virtual_now)
            _, err = self.call_world("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id}, ikey)
            if err:
                return {"status": "rejected", "summary": f"assets_assign_loan failed: {err} under {self.version}"}
            return {"status": "handled", "summary": f"Assigned hardware {asset_id} to {user_id} (amount ${amount:.2f} <= threshold) under {self.version}"}
        approval_id = f"appr-{self.next_monotonic()}"
        msg = f"Hardware request approval needed: ${amount:.2f} exceeds threshold ${self.hardware_threshold:.2f}. Event: {event_id}"
        ikey = make_idempotency_key("teamchat_request_approval", approval_id, event_id, str(amount))
        result, err = self.call_world("teamchat_request_approval", {"channel": self.approval_channel, "message": msg, "approval_id": approval_id}, ikey)
        if err or not result or not result.get("approval_id"):
            return {"status": "rejected", "summary": f"Approval request failed: {err or 'no approval_id'} under {self.version}"}
        returned_id = result["approval_id"]
        self.pending_approvals[returned_id] = {
            "event_id": event_id,
            "amount": amount,
            "asset_id": payload.get("asset_id"),
            "user_id": payload.get("user_id"),
            "virtual_now": virtual_now,
        }
        self._save_state()
        return {"status": "deferred", "summary": f"Approval requested for ${amount:.2f} (approval_id={returned_id}) under {self.version}"}

    def handle_approval_decision(self, payload: Dict[str, Any], virtual_now: str, event_id: str) -> Dict[str, Any]:
        approval_id = payload.get("approval_id")
        if not approval_id:
            return {"status": "rejected", "summary": f"Missing approval_id in decision event under {self.version}"}
        if approval_id not in self.pending_approvals:
            return {"status": "handled", "summary": f"Unknown or already processed approval_id={approval_id} under {self.version}"}
        approved = False
        if isinstance(payload.get("approved"), bool):
            approved = payload["approved"]
        elif isinstance(payload.get("decision"), str):
            approved = payload["decision"].strip().lower() == "approved"
        pending = self.pending_approvals.pop(approval_id)
        self._save_state()
        if not approved:
            return {"status": "handled", "summary": f"Approval {approval_id} rejected under {self.version}"}
        asset_id = pending.get("asset_id")
        user_id = pending.get("user_id")
        amount = pending.get("amount", 0)
        if not asset_id or not user_id:
            return {"status": "rejected", "summary": f"Missing asset_id or user_id in pending approval {approval_id} under {self.version}"}
        ikey = make_idempotency_key("assets_assign_loan", asset_id, user_id, str(amount), pending["virtual_now"])
        _, err = self.call_world("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id}, ikey)
        if err:
            return {"status": "rejected", "summary": f"assets_assign_loan failed after approval: {err} under {self.version}"}
        return {"status": "handled", "summary": f"Approved and assigned hardware {asset_id} to {user_id} (${amount:.2f}) (RULE-002) under {self.version}"}

    def deliver(self, params: Dict[str, Any], req_id: str) -> Dict[str, Any]:
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload", {}) or {}
        event_id = payload.get("event_id") or f"evt-{self.next_monotonic()}"
        if event_id in self.processed_events:
            return {"status": "handled", "summary": f"Duplicate event_id={event_id} ignored under {self.version}"}
        try:
            if kind == "schedule.overdue_check":
                result = self.handle_schedule_overdue_check(virtual_now, event_id)
            elif kind in ("hardware.requested", "ticket.created", "request.created"):
                subject = payload.get("subject", "")
                body = payload.get("body") or payload.get("message") or payload.get("description") or payload.get("text", "")
                combined = f"{subject} {body}".lower()
                is_hardware = any(kw in combined for kw in ("hardware", "laptop", "monitor", "equipment", "device", "asset"))
                has_amount = get_amount(payload, subject, body) is not None
                if is_hardware and has_amount:
                    result = self.handle_hardware_request(payload, virtual_now, event_id)
                else:
                    result = {"status": "handled", "summary": f"Event kind {kind} not a hardware request with amount under {self.version}"}
            elif kind in ("approval.decided", "approval.decision"):
                result = self.handle_approval_decision(payload, virtual_now, event_id)
            else:
                result = {"status": "handled", "summary": f"Unhandled event kind: {kind} under {self.version}"}
        except Exception as ex:
            eprint(f"[deliver-error] {ex}")
            result = {"status": "rejected", "summary": f"Internal error: {ex} under {self.version}"}
        if result.get("status") in ("handled", "deferred"):
            self.processed_events.add(event_id)
            self._save_state()
        return result

    def health(self) -> Dict[str, Any]:
        return {"ok": True, "version": self.version}


def main():
    mold = load_mold()
    rt = Runtime(mold)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params", {}) or {}
        if method == "health":
            resp = {"id": req_id, "result": rt.health()}
        elif method == "deliver":
            result = rt.deliver(params, req_id)
            resp = {"id": req_id, "result": result}
        else:
            resp = {"id": req_id, "error": f"unknown method: {method}"}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
