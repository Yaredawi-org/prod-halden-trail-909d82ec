import json
import os
import sys
import hashlib
import re
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)


def parse_date_flexible(s: str) -> Optional[date]:
    """Parse YYYY-MM-DD or ISO-8601 UTC timestamp to date."""
    if not s:
        return None
    s = s.strip()
    try:
        if 'T' in s:
            dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.date()
        return datetime.strptime(s, '%Y-%m-%d').date()
    except Exception as ex:
        eprint(f"[date-parse-error] {s}: {ex}")
        return None


def extract_amount(text: str) -> Optional[float]:
    """Extract first $amount from text, return float rounded to 2 decimals."""
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return round(float(m.group(1).replace(',', '')), 2)
        except ValueError:
            return None
    return None


def get_amount(payload: Dict[str, Any], subject: str, body: str) -> Optional[float]:
    """Read amount from structured fields first, then free text."""
    for key in ('amount', 'amount_usd', 'loan_amount_usd', 'value_usd'):
        v = payload.get(key)
        if v is not None:
            try:
                return round(float(v), 2)
            except (ValueError, TypeError):
                pass
    combined = f"{subject or ''} {body or ''}"
    return extract_amount(combined)


def get_duration_days(payload: Dict[str, Any]) -> Optional[int]:
    """Read loan_duration_days from payload."""
    v = payload.get('loan_duration_days')
    if v is not None:
        try:
            return int(v)
        except (ValueError, TypeError):
            pass
    return None


def get_loan_type(payload: Dict[str, Any], subject: str, body: str) -> str:
    """Infer loan type from structured field or keywords."""
    lt = payload.get('loan_type') or payload.get('type')
    if lt:
        return str(lt).lower()
    combined = f"{subject or ''} {body or ''}".lower()
    if 'hardware' in combined:
        return 'hardware'
    if 'equipment' in combined:
        return 'equipment'
    return 'standard'


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Deterministic SHA-256 key including tool_name."""
    data = '|'.join([tool_name] + [str(p) for p in parts])
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def world_call(stdout, stdin, tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Send world.call, read one response line. Returns (result_dict, error_str)."""
    cid = f"wc-{tool_name}-{make_idempotency_key(tool_name, json.dumps(arguments, sort_keys=True))}"
    msg = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments}}
    if idempotency_key is not None:
        msg["params"]["idempotency_key"] = idempotency_key
    stdout.write(json.dumps(msg) + "\n")
    stdout.flush()
    line = stdin.readline()
    if not line:
        return None, "EOF reading world.call response"
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as ex:
        return None, f"invalid JSON from world: {ex}"
    if "error" in resp:
        return None, resp["error"]
    return resp.get("result"), None


def load_mold(script_dir: Path) -> Dict[str, Any]:
    mold_path = script_dir / "mold.json"
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)


def load_state(state_path: Optional[Path]) -> Dict[str, Any]:
    if state_path and state_path.exists():
        try:
            with state_path.open('r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as ex:
            eprint(f"[state-load-error] {ex}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def save_state(state_path: Optional[Path], state: Dict[str, Any]) -> None:
    if not state_path:
        return
    tmp = state_path.with_suffix(state_path.suffix + ".tmp")
    try:
        with tmp.open('w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        tmp.replace(state_path)
    except Exception as ex:
        eprint(f"[state-save-error] {ex}")
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def is_processed(state: Dict[str, Any], event_id: str) -> bool:
    return event_id in state.get("processed_events", [])


def mark_processed(state: Dict[str, Any], event_id: str) -> None:
    lst = state.setdefault("processed_events", [])
    if event_id not in lst:
        lst.append(event_id)


def handle_ticket_created(
    stdout, stdin,
    mold: Dict[str, Any],
    state: Dict[str, Any],
    virtual_now: date,
    payload: Dict[str, Any],
    event_id: str
) -> Tuple[str, List[str]]:
    """Handle ticket.created. Returns (status, applied_rule_ids)."""
    policy = mold.get("policy_params", {})
    max_days = int(policy.get("standard_loan_max_days", 14))
    threshold = float(policy.get("hardware_approval_threshold_usd", 300))
    channel = policy.get("approval_channel", "#it-ops")
    idempotency_required = bool(policy.get("idempotency_key_required", True))

    subject = payload.get("subject", "") or ""
    body = payload.get("message", "") or payload.get("description", "") or payload.get("body", "") or payload.get("text", "") or ""
    loan_type = get_loan_type(payload, subject, body)
    amount = get_amount(payload, subject, body)
    duration = get_duration_days(payload)
    ticket_id = payload.get("ticket_id") or payload.get("id") or event_id
    requester = payload.get("requester") or payload.get("user") or payload.get("email") or "unknown"
    asset_id = payload.get("asset_id") or payload.get("asset")

    applied = []

    # Structured-first: non-threshold workflows with explicit entity+user and no amount
    # (No such distinct non-threshold tool exists in this mold; all loan paths have amounts)

    # Rule: auto_approve_standard_loan
    if loan_type in ("standard", "equipment") and duration is not None and duration <= max_days:
        amt = amount if amount is not None else 0.0
        if amt <= threshold:
            if not asset_id:
                # Ask for missing asset_id
                ik = make_idempotency_key("helpdesk_reply", ticket_id, "ask-asset")
                world_call(stdout, stdin, "helpdesk_reply", {
                    "ticket_id": ticket_id,
                    "message": f"Please provide the asset ID for the equipment loan."
                }, ik)
                return "deferred", ["auto_approve_standard_loan"]
            ik_loan = make_idempotency_key("assets_assign_loan", ticket_id, asset_id, str(duration), str(amt)) if idempotency_required else None
            res, err = world_call(stdout, stdin, "assets_assign_loan", {
                "asset_id": asset_id,
                "user_id": requester,
                "loan_days": duration,
                "amount_usd": amt
            }, ik_loan)
            if err:
                eprint(f"[assets_assign_loan error] {err}")
                return "rejected", ["auto_approve_standard_loan"]
            ik_status = make_idempotency_key("helpdesk_set_status", ticket_id, "resolved")
            world_call(stdout, stdin, "helpdesk_set_status", {"ticket_id": ticket_id, "status": "resolved"}, ik_status)
            ik_reply = make_idempotency_key("helpdesk_reply", ticket_id, "auto-approved")
            world_call(stdout, stdin, "helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Your equipment loan request (asset {asset_id}, {duration} days, ${amt:.2f}) has been auto-approved per policy."
            }, ik_reply)
            applied.append("auto_approve_standard_loan")
            return "handled", applied

    # Rule: request_approval_high_value_hardware
    if loan_type == "hardware" and amount is not None and amount > threshold:
        if not asset_id:
            ik = make_idempotency_key("helpdesk_reply", ticket_id, "ask-asset")
            world_call(stdout, stdin, "helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Please provide the asset ID for the hardware request."
            }, ik)
            return "deferred", ["request_approval_high_value_hardware"]
        ik_approval = make_idempotency_key("teamchat_request_approval", ticket_id, asset_id, str(amount), str(duration or 0))
        res, err = world_call(stdout, stdin, "teamchat_request_approval", {
            "channel": channel,
            "message": f"Hardware loan approval needed: ticket {ticket_id}, asset {asset_id}, {duration or '?'} days, ${amount:.2f}, requester {requester}",
            "requester": requester,
            "amount_usd": amount
        }, ik_approval)
        if err or not res or "approval_id" not in res:
            eprint(f"[teamchat_request_approval error] {err or 'missing approval_id'}")
            ik_reply = make_idempotency_key("helpdesk_reply", ticket_id, "approval-failed")
            world_call(stdout, stdin, "helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": "Failed to request approval. Please contact IT operations."
            }, ik_reply)
            return "rejected", ["request_approval_high_value_hardware"]
        approval_id = res["approval_id"]
        state.setdefault("pending_approvals", {})[approval_id] = {
            "ticket_id": ticket_id,
            "asset_id": asset_id,
            "user_id": requester,
            "loan_days": duration,
            "amount_usd": amount,
            "event_id": event_id
        }
        ik_note = make_idempotency_key("helpdesk_note", ticket_id, "approval-requested")
        world_call(stdout, stdin, "helpdesk_note", {
            "ticket_id": ticket_id,
            "note": f"Approval requested in {channel} (approval_id: {approval_id}). Awaiting decision."
        }, ik_note)
        applied.append("request_approval_high_value_hardware")
        return "deferred", applied

    # Fallback: ask for missing info
    if amount is None:
        ik = make_idempotency_key("helpdesk_reply", ticket_id, "ask-amount")
        world_call(stdout, stdin, "helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": "Please specify the loan amount (e.g., $250) and loan duration in days."
        }, ik)
        return "deferred", []
    if duration is None:
        ik = make_idempotency_key("helpdesk_reply", ticket_id, "ask-duration")
        world_call(stdout, stdin, "helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": "Please specify the loan duration in days."
        }, ik)
        return "deferred", []
    if not asset_id:
        ik = make_idempotency_key("helpdesk_reply", ticket_id, "ask-asset")
        world_call(stdout, stdin, "helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": "Please provide the asset ID."
        }, ik)
        return "deferred", []

    return "rejected", []


def handle_approval_decided(
    stdout, stdin,
    mold: Dict[str, Any],
    state: Dict[str, Any],
    virtual_now: date,
    payload: Dict[str, Any],
    event_id: str
) -> Tuple[str, List[str]]:
    """Handle approval.decided. Returns (status, applied_rule_ids)."""
    approval_id = payload.get("approval_id")
    if not approval_id:
        return "rejected", []
    approved = payload.get("approved")
    if approved is None:
        decision = str(payload.get("decision", "")).lower()
        approved = decision == "approved"
    pending = state.get("pending_approvals", {}).pop(approval_id, None)
    if not pending:
        return "handled", []
    dedup_key = f"approval:{approval_id}:{approved}"
    if dedup_key in state.get("completed_actions", {}):
        return "handled", ["request_approval_high_value_hardware"]
    applied = []
    if approved:
        ticket_id = pending.get("ticket_id")
        asset_id = pending.get("asset_id")
        user_id = pending.get("user_id")
        loan_days = pending.get("loan_days")
        amount = pending.get("amount_usd")
        if not all([ticket_id, asset_id, user_id, loan_days is not None, amount is not None]):
            eprint(f"[approval] missing fields in pending: {pending}")
            return "rejected", ["request_approval_high_value_hardware"]
        ik_loan = make_idempotency_key("assets_assign_loan", ticket_id, asset_id, str(loan_days), str(amount))
        res, err = world_call(stdout, stdin, "assets_assign_loan", {
            "asset_id": asset_id,
            "user_id": user_id,
            "loan_days": loan_days,
            "amount_usd": amount
        }, ik_loan)
        if err:
            eprint(f"[assets_assign_loan error] {err}")
            return "rejected", ["request_approval_high_value_hardware"]
        ik_status = make_idempotency_key("helpdesk_set_status", ticket_id, "approved")
        world_call(stdout, stdin, "helpdesk_set_status", {"ticket_id": ticket_id, "status": "approved"}, ik_status)
        ik_reply = make_idempotency_key("helpdesk_reply", ticket_id, "approved")
        world_call(stdout, stdin, "helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your hardware loan request (asset {asset_id}, {loan_days} days, ${amount:.2f}) has been approved."
        }, ik_reply)
        applied.append("request_approval_high_value_hardware")
    else:
        ticket_id = pending.get("ticket_id")
        if ticket_id:
            ik_reply = make_idempotency_key("helpdesk_reply", ticket_id, "rejected")
            world_call(stdout, stdin, "helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": "Your hardware loan request was not approved."
            }, ik_reply)
        applied.append("request_approval_high_value_hardware")
    state.setdefault("completed_actions", {})[dedup_key] = True
    return "handled", applied


def handle_schedule_overdue_check(
    stdout, stdin,
    mold: Dict[str, Any],
    state: Dict[str, Any],
    virtual_now: date,
    payload: Dict[str, Any],
    event_id: str
) -> Tuple[str, List[str]]:
    """Handle schedule.overdue_check. Returns (status, applied_rule_ids)."""
    policy = mold.get("policy_params", {})
    max_days = int(policy.get("standard_loan_max_days", 14))
    channel = policy.get("approval_channel", "#it-ops")
    applied = []
    res, err = world_call(stdout, stdin, "loans_list_active", {}, None)
    if err:
        eprint(f"[loans_list_active error] {err}")
        return "rejected", ["daily_overdue_loan_flagging"]
    loans = []
    if isinstance(res, dict):
        for key in ("records", "items", "loans", "data"):
            if key in res and isinstance(res[key], list):
                loans = res[key]
                break
        if not loans:
            loans = list(res.values()) if all(isinstance(v, dict) for v in res.values()) else []
    elif isinstance(res, list):
        loans = res
    overdue = []
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        start_str = loan.get("loan_start_date") or loan.get("start_date")
        start_date = parse_date_flexible(start_str) if start_str else None
        if not start_date:
            continue
        due_date = start_date + timedelta(days=max_days)
        if due_date < virtual_now:
            overdue.append({
                "loan_id": loan.get("loan_id") or loan.get("id"),
                "asset_id": loan.get("asset_id"),
                "user_id": loan.get("user_id"),
                "start_date": start_str,
                "due_date": due_date.isoformat(),
                "days_overdue": (virtual_now - due_date).days
            })
    if overdue:
        lines = [f"- Loan {o['loan_id']}: asset {o['asset_id']}, user {o['user_id']}, due {o['due_date']}, {o['days_overdue']} days overdue" for o in overdue]
        msg = "Overdue equipment loans:\n" + "\n".join(lines)
    else:
        msg = "No overdue equipment loans found."
    ik_post = make_idempotency_key("teamchat_post", channel, "overdue", virtual_now.isoformat())
    world_call(stdout, stdin, "teamchat_post", {"channel": channel, "message": msg}, ik_post)
    applied.append("daily_overdue_loan_flagging")
    return "handled", applied


def main() -> None:
    script_dir = Path(__file__).parent.resolve()
    mold = load_mold(script_dir)
    version = mold.get("version", "v1")
    event_kinds = set(mold.get("event_kinds", []))
    state_path_str = os.environ.get("RUNTIME_STATE_PATH")
    state_path = Path(state_path_str).resolve() if state_path_str else None
    state = load_state(state_path)
    if not state_path:
        eprint("[info] RUNTIME_STATE_PATH not set; using in-memory state (persists across deliveries, lost on process exit)")
    else:
        eprint(f"[info] Using persistent state at {state_path}")

    stdin = sys.stdin
    stdout = sys.stdout

    while True:
        line = stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as ex:
            eprint(f"[json-decode-error] {ex}")
            continue
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params", {}) or {}
        if method == "health":
            resp = {"id": req_id, "result": {"ok": True, "version": version}}
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()
            continue
        if method != "deliver":
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method}"}}
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()
            continue
        kind = params.get("kind", "")
        virtual_now_str = params.get("virtual_now", "")
        payload = params.get("payload", {}) or {}
        event_id = payload.get("event_id") or f"evt-{make_idempotency_key('event', kind, virtual_now_str, json.dumps(payload, sort_keys=True))}"
        if is_processed(state, event_id):
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored (v{version})"}}
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()
            continue
        virtual_now = parse_date_flexible(virtual_now_str) or date.today()
        status = "rejected"
        applied_rules = []
        try:
            if kind == "ticket.created":
                status, applied_rules = handle_ticket_created(stdout, stdin, mold, state, virtual_now, payload, event_id)
            elif kind == "approval.decided":
                status, applied_rules = handle_approval_decided(stdout, stdin, mold, state, virtual_now, payload, event_id)
            elif kind == "schedule.overdue_check":
                status, applied_rules = handle_schedule_overdue_check(stdout, stdin, mold, state, virtual_now, payload, event_id)
            else:
                status = "rejected"
                applied_rules = []
        except Exception as ex:
            eprint(f"[handler-error] {kind}: {ex}")
            status = "rejected"
            applied_rules = []
        if status in ("handled", "deferred"):
            mark_processed(state, event_id)
        save_state(state_path, state)
        rule_part = f" ({', '.join(applied_rules)})" if applied_rules else ""
        summary = f"Completed {kind}{rule_part} under {version}"
        resp = {"id": req_id, "result": {"status": status, "summary": summary}}
        stdout.write(json.dumps(resp) + "\n")
        stdout.flush()

if __name__ == "__main__":
    main()
