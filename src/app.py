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


def parse_date_flexible(date_str: str) -> Optional[datetime.date]:
    """Parse YYYY-MM-DD or full ISO-8601 UTC timestamp to date."""
    if not date_str:
        return None
    try:
        return datetime.date.fromisoformat(date_str[:10])
    except Exception as ex:
        eprint(f"[WARN] Failed to parse date '{date_str}': {ex}")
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


def get_body_text(payload: Dict[str, Any]) -> str:
    """Combine common body aliases with subject."""
    parts = []
    for key in ('subject', 'message', 'description', 'body', 'text'):
        val = payload.get(key)
        if val:
            parts.append(str(val))
    return ' '.join(parts)


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Deterministic SHA-256 key including tool_name."""
    data = '|'.join([tool_name] + [str(p) for p in parts])
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def load_mold(script_dir: Path) -> Dict[str, Any]:
    mold_path = script_dir / 'mold.json'
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)


def load_state(state_path: Optional[Path]) -> Dict[str, Any]:
    if state_path and state_path.exists():
        try:
            with state_path.open('r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as ex:
            eprint(f"[WARN] Failed to load state from {state_path}: {ex}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def save_state(state_path: Optional[Path], state: Dict[str, Any]) -> None:
    if not state_path:
        return
    tmp = state_path.with_suffix('.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        tmp.replace(state_path)
    except Exception as ex:
        eprint(f"[ERROR] Failed to save state to {state_path}: {ex}")


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Send world.call, read one response line. Returns (result_dict, error_str)."""
    cid = f"wc-{tool_name}-{hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest()[:8]}"
    req = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world.call response"
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as ex:
        return None, f"Invalid JSON from world.call: {ex}"
    if 'error' in resp:
        return None, resp['error']
    return resp.get('result'), None


def list_active_loans() -> List[Dict[str, Any]]:
    """Call loans_list_active (read-only, idempotency_key=null)."""
    result, err = world_call('loans_list_active', {}, None)
    if err:
        eprint(f"[ERROR] loans_list_active failed: {err}")
        return []
    if not isinstance(result, dict):
        return []
    for key in ('loans', 'records', 'items'):
        val = result.get(key)
        if isinstance(val, list):
            return val
        if isinstance(val, dict):
            return list(val.values())
    return []


def post_to_channel(channel: str, message: str) -> bool:
    """Call teamchat_post."""
    ikey = make_idempotency_key('teamchat_post', channel, message)
    result, err = world_call('teamchat_post', {'channel': channel, 'message': message}, ikey)
    if err:
        eprint(f"[ERROR] teamchat_post failed: {err}")
        return False
    return True


def request_approval(channel: str, message: str, amount: float, request_id: str) -> Optional[str]:
    """Call teamchat_request_approval, return approval_id or None."""
    ikey = make_idempotency_key('teamchat_request_approval', channel, request_id, str(amount))
    result, err = world_call('teamchat_request_approval', {'channel': channel, 'message': message, 'amount_usd': amount}, ikey)
    if err:
        eprint(f"[ERROR] teamchat_request_approval failed: {err}")
        return None
    if not isinstance(result, dict):
        return None
    return result.get('approval_id')


def assign_loan(asset_id: str, user_id: str, due_date: str) -> bool:
    """Call assets_assign_loan."""
    ikey = make_idempotency_key('assets_assign_loan', asset_id, user_id, due_date)
    result, err = world_call('assets_assign_loan', {'asset_id': asset_id, 'user_id': user_id, 'due_date': due_date}, ikey)
    if err:
        eprint(f"[ERROR] assets_assign_loan failed: {err}")
        return False
    return True


def reply_helpdesk(ticket_id: str, message: str) -> bool:
    """Call helpdesk_reply."""
    ikey = make_idempotency_key('helpdesk_reply', ticket_id, message)
    result, err = world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': message}, ikey)
    if err:
        eprint(f"[ERROR] helpdesk_reply failed: {err}")
        return False
    return True


def note_helpdesk(ticket_id: str, message: str) -> bool:
    """Call helpdesk_note."""
    ikey = make_idempotency_key('helpdesk_note', ticket_id, message)
    result, err = world_call('helpdesk_note', {'ticket_id': ticket_id, 'message': message}, ikey)
    if err:
        eprint(f"[ERROR] helpdesk_note failed: {err}")
        return False
    return True


def set_status_helpdesk(ticket_id: str, status: str) -> bool:
    """Call helpdesk_set_status."""
    ikey = make_idempotency_key('helpdesk_set_status', ticket_id, status)
    result, err = world_call('helpdesk_set_status', {'ticket_id': ticket_id, 'status': status}, ikey)
    if err:
        eprint(f"[ERROR] helpdesk_set_status failed: {err}")
        return False
    return True


def handle_overdue_check(virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, List[str]]:
    """RULE-001: Daily equipment loan overdue detection."""
    policy = mold.get('policy_params', {})
    loan_duration = int(policy.get('loan_duration_days', 14))
    channel = policy.get('approval_channel', '#it-ops')
    vdate = parse_date_flexible(virtual_now)
    if not vdate:
        return "rejected", ["Invalid virtual_now date"]
    loans = list_active_loans()
    applied = []
    for loan in loans:
        loan_id = loan.get('loan_id') or loan.get('id')
        start_str = loan.get('start_date') or loan.get('loan_date')
        if not loan_id or not start_str:
            continue
        start_date = parse_date_flexible(start_str)
        if not start_date:
            continue
        age = (vdate - start_date).days
        if age > loan_duration:
            asset = loan.get('asset_id', 'unknown')
            user = loan.get('user_id', 'unknown')
            msg = f"OVERDUE LOAN: Loan {loan_id} (asset {asset}, user {user}) is {age} days old (limit {loan_duration} days)."
            if post_to_channel(channel, msg):
                applied.append(f"RULE-001:{loan_id}")
    summary = f"Overdue check completed: {len(applied)} overdue loans posted to {channel}" if applied else "No overdue loans found"
    return "handled", [summary] + applied


def handle_hardware_request(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, List[str]]:
    """RULE-002: Hardware request approval gating."""
    policy = mold.get('policy_params', {})
    threshold = float(policy.get('hardware_approval_threshold_usd', 300))
    channel = policy.get('approval_channel', '#it-ops')
    ticket_id = payload.get('ticket_id') or payload.get('request_id')
    user_id = payload.get('user_id') or payload.get('requester_id')
    asset_id = payload.get('asset_id')
    amount = None
    for key in ('amount', 'amount_usd', 'requested_amount', 'cost'):
        val = payload.get(key)
        if val is not None:
            try:
                amount = float(val)
                break
            except (ValueError, TypeError):
                pass
    if amount is None:
        body = get_body_text(payload)
        amount = extract_amount(body)
    if amount is None:
        if ticket_id:
            reply_helpdesk(ticket_id, "Please specify the hardware cost (e.g., $350) so we can process your request.")
        return "deferred", ["Missing amount for hardware request"]
    amount = round(amount, 2)
    if amount <= threshold:
        if not (asset_id and user_id):
            if ticket_id:
                reply_helpdesk(ticket_id, "Missing asset_id or user_id for loan assignment.")
            return "rejected", ["Missing asset_id or user_id"]
        due_date = (parse_date_flexible(virtual_now) + datetime.timedelta(days=int(mold.get('policy_params', {}).get('loan_duration_days', 14)))).isoformat()
        if assign_loan(asset_id, user_id, due_date):
            if ticket_id:
                reply_helpdesk(ticket_id, f"Hardware request approved and loan assigned (asset {asset_id}, due {due_date}).")
            return "handled", [f"RULE-002:auto-approved:{ticket_id}"]
        return "rejected", ["Loan assignment failed"]
    approval_msg = f"Hardware request {ticket_id or 'unknown'} for user {user_id or 'unknown'} requests ${amount:.2f} (exceeds ${threshold:.2f} threshold). Approve to provision."
    approval_id = request_approval(channel, approval_msg, amount, ticket_id or 'unknown')
    if not approval_id:
        if ticket_id:
            reply_helpdesk(ticket_id, "Failed to request approval. Please try again.")
        return "rejected", ["Approval request failed"]
    action_key = f"assign_loan:{asset_id}:{user_id}:{amount}:{ticket_id}"
    state['pending_approvals'][approval_id] = {
        'action': action_key,
        'ticket_id': ticket_id,
        'asset_id': asset_id,
        'user_id': user_id,
        'amount': amount,
        'virtual_now': virtual_now
    }
    if ticket_id:
        note_helpdesk(ticket_id, f"Approval requested (ID: {approval_id}) for ${amount:.2f} hardware request.")
    return "deferred", [f"RULE-002:approval_requested:{approval_id}"]


def handle_approval_decision(payload: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, List[str]]:
    """Handle approval.decision events."""
    approval_id = payload.get('approval_id')
    approved = payload.get('approved')
    decision = payload.get('decision')
    if approved is None and decision is not None:
        approved = str(decision).strip().lower() == 'approved'
    if approval_id is None or approved is None:
        return "rejected", ["Missing approval_id or decision"]
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return "handled", [f"Approval {approval_id} not found or already processed"]
    ticket_id = pending.get('ticket_id')
    if approved:
        asset_id = pending.get('asset_id')
        user_id = pending.get('user_id')
        amount = pending.get('amount')
        virtual_now = pending.get('virtual_now')
        if not (asset_id and user_id):
            if ticket_id:
                reply_helpdesk(ticket_id, "Approval granted but missing asset_id or user_id.")
            return "rejected", ["Missing asset_id or user_id after approval"]
        loan_duration = int(mold.get('policy_params', {}).get('loan_duration_days', 14))
        due_date = (parse_date_flexible(virtual_now) + datetime.timedelta(days=loan_duration)).isoformat()
        if assign_loan(asset_id, user_id, due_date):
            if ticket_id:
                reply_helpdesk(ticket_id, f"Hardware request approved and loan assigned (asset {asset_id}, due {due_date}).")
            return "handled", [f"RULE-002:approved:{approval_id}"]
        if ticket_id:
            reply_helpdesk(ticket_id, "Approval granted but loan assignment failed.")
        return "rejected", ["Loan assignment failed after approval"]
    else:
        if ticket_id:
            reply_helpdesk(ticket_id, "Hardware request was not approved.")
        return "handled", [f"RULE-002:rejected:{approval_id}"]


def route_event(kind: str, payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, List[str]]:
    if kind == 'schedule.overdue_check':
        return handle_overdue_check(virtual_now, mold, state)
    if kind in ('ticket.created', 'request.created', 'hardware.requested'):
        return handle_hardware_request(payload, virtual_now, mold, state)
    if kind in ('approval.decision', 'approval.decided'):
        return handle_approval_decision(payload, mold, state)
    return "rejected", [f"Unsupported event kind: {kind}"]


def main() -> None:
    script_dir = Path(__file__).parent.resolve()
    mold = load_mold(script_dir)
    version = mold.get('version', 'v1')
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str).resolve() if state_path_str else None
    state = load_state(state_path)
    processed = set(state.get('processed_events', []))
    eprint(f"[INFO] Halden Trail policy engine v{version} started. State path: {state_path or 'in-memory'}")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as ex:
            eprint(f"[ERROR] Invalid JSON input: {ex}")
            continue
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params', {})
        if method == 'health':
            resp = {"id": req_id, "result": {"ok": True, "version": version}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        if method != 'deliver':
            resp = {"id": req_id, "error": f"Unknown method: {method}"}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload', {})
        event_id = payload.get('event_id') or f"evt-{hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]}"
        if event_id in processed:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        try:
            status, details = route_event(kind, payload, virtual_now, mold, state)
        except Exception as ex:
            eprint(f"[ERROR] Unhandled exception in route_event: {ex}")
            status, details = "rejected", [f"Internal error: {ex}"]
        summary = '; '.join(details) + f" under {version}"
        if status in ("handled", "deferred"):
            processed.add(event_id)
            state['processed_events'] = list(processed)[-1000:]
            save_state(state_path, state)
        resp = {"id": req_id, "result": {"status": status, "summary": summary}}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()

if __name__ == '__main__':
    main()
