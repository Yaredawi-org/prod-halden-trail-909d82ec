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
        if 'T' in date_str:
            dt = datetime.datetime.fromisoformat(date_str.replace('Z', '+00:00'))
            return dt.date()
        return datetime.date.fromisoformat(date_str)
    except Exception as ex:
        eprint(f"[WARN] Failed to parse date '{date_str}': {ex}")
        return None


def extract_amount(text: str) -> Optional[float]:
    """Extract first $ amount from text, return float rounded to 2 decimals."""
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return round(float(m.group(1).replace(',', '')), 2)
        except ValueError:
            return None
    return None


def get_combined_text(payload: Dict[str, Any]) -> str:
    """Combine subject and common body fields for text search."""
    parts = []
    for key in ('subject', 'message', 'description', 'body', 'text'):
        val = payload.get(key)
        if val:
            parts.append(str(val))
    return ' '.join(parts)


def get_structured_amount(payload: Dict[str, Any]) -> Optional[float]:
    """Read amount from structured fields first."""
    for key in ('amount', 'amount_usd', 'requested_amount', 'cost', 'price'):
        val = payload.get(key)
        if val is not None:
            try:
                return round(float(val), 2)
            except (ValueError, TypeError):
                pass
    return None


def make_idempotency_key(*parts: str) -> str:
    """Deterministic SHA-256 idempotency key from parts."""
    joined = '|'.join(str(p) for p in parts)
    return hashlib.sha256(joined.encode('utf-8')).hexdigest()[:32]


def load_mold_config(script_dir: Path) -> Dict[str, Any]:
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
    try:
        tmp = state_path.with_suffix('.tmp')
        with tmp.open('w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        tmp.replace(state_path)
    except Exception as ex:
        eprint(f"[WARN] Failed to save state to {state_path}: {ex}")


def call_world(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Call a world tool via stdio JSON-RPC. Returns (result_dict, error_str)."""
    cid = make_idempotency_key('call', tool_name, json.dumps(arguments, sort_keys=True))
    req = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments}}
    if idempotency_key is not None:
        req["params"]["idempotency_key"] = idempotency_key
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world response"
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as ex:
        return None, f"Invalid JSON from world: {ex}"
    if 'error' in resp:
        return None, resp['error']
    return resp.get('result'), None


def handle_overdue_check(virtual_now: str, state: Dict[str, Any], mold: Dict[str, Any], state_path: Optional[Path]) -> Tuple[str, str]:
    """RULE-001: Daily equipment loan overdue detection."""
    policy = mold.get('policy_params', {})
    loan_duration = policy.get('loan_duration_days', 14)
    approval_channel = policy.get('approval_channel', '#it-ops')
    vdate = parse_date_flexible(virtual_now)
    if not vdate:
        return "rejected", f"Invalid virtual_now date: {virtual_now}"
    
    result, err = call_world('loans_list_active', {}, None)
    if err:
        return "rejected", f"loans_list_active failed: {err}"
    
    loans = []
    if isinstance(result, dict):
        for key in ('loans', 'records', 'items', 'data'):
            val = result.get(key)
            if isinstance(val, list):
                loans = val
                break
            elif isinstance(val, dict):
                loans = list(val.values())
                break
    elif isinstance(result, list):
        loans = result
    
    overdue_loans = []
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        loan_date_str = loan.get('loan_date') or loan.get('start_date') or loan.get('created_at')
        loan_date = parse_date_flexible(loan_date_str) if loan_date_str else None
        if not loan_date:
            continue
        age = (vdate - loan_date).days
        if age > loan_duration:
            overdue_loans.append(loan)
    
    if not overdue_loans:
        return "handled", f"No overdue loans found under {mold.get('version', 'v1')}"
    
    posted = 0
    for loan in overdue_loans:
        loan_id = loan.get('loan_id') or loan.get('id') or loan.get('asset_id')
        asset_name = loan.get('asset_name') or loan.get('name') or loan.get('asset', 'Unknown asset')
        user = loan.get('user') or loan.get('borrower') or loan.get('assignee', 'Unknown user')
        loan_date_str = loan.get('loan_date') or loan.get('start_date') or loan.get('created_at', 'Unknown date')
        age = (vdate - parse_date_flexible(loan_date_str)).days if parse_date_flexible(loan_date_str) else 'unknown'
        msg = f"[OVERDUE] Loan {loan_id}: {asset_name} assigned to {user} since {loan_date_str} ({age} days overdue, limit {loan_duration} days)"
        ikey = make_idempotency_key('teamchat_post', 'overdue', str(loan_id), virtual_now)
        _, err = call_world('teamchat_post', {"channel": approval_channel, "message": msg}, ikey)
        if not err:
            posted += 1
        else:
            eprint(f"[WARN] teamchat_post failed for loan {loan_id}: {err}")
    
    return "handled", f"Posted {posted} overdue loan(s) to {approval_channel} under {mold.get('version', 'v1')}"


def handle_hardware_request(payload: Dict[str, Any], virtual_now: str, state: Dict[str, Any], mold: Dict[str, Any], state_path: Optional[Path]) -> Tuple[str, str]:
    """RULE-002: Hardware request approval gating."""
    policy = mold.get('policy_params', {})
    threshold = policy.get('hardware_approval_threshold_usd', 300)
    approval_channel = policy.get('approval_channel', '#it-ops')
    
    event_id = payload.get('event_id') or payload.get('request_id') or payload.get('ticket_id')
    if not event_id:
        combined = get_combined_text(payload)
        event_id = make_idempotency_key('hwreq', combined, virtual_now)
    
    if event_id in state.get('processed_events', []):
        return "handled", f"Duplicate event {event_id} ignored under {mold.get('version', 'v1')}"
    
    amount = get_structured_amount(payload)
    if amount is None:
        combined = get_combined_text(payload)
        amount = extract_amount(combined)
    
    if amount is None:
        return "rejected", f"Missing amount for hardware request {event_id} under {mold.get('version', 'v1')}"
    
    if amount <= threshold:
        asset_id = payload.get('asset_id') or payload.get('asset') or payload.get('item_id')
        user_id = payload.get('user_id') or payload.get('user') or payload.get('assignee') or payload.get('requester')
        if not asset_id or not user_id:
            return "rejected", f"Missing asset_id or user_id for hardware request {event_id} under {mold.get('version', 'v1')}"
        ikey = make_idempotency_key('assets_assign_loan', str(asset_id), str(user_id), virtual_now)
        _, err = call_world('assets_assign_loan', {"asset_id": asset_id, "user_id": user_id}, ikey)
        if err:
            return "rejected", f"assets_assign_loan failed: {err}"
        state.setdefault('completed_actions', {})[event_id] = {"action": "assets_assign_loan", "asset_id": asset_id, "user_id": user_id, "amount": amount}
        save_state(state_path, state)
        return "handled", f"Assigned asset {asset_id} to {user_id} (amount ${amount:.2f} <= ${threshold}) under {mold.get('version', 'v1')}"
    
    approval_payload = {
        "channel": approval_channel,
        "message": f"Hardware request {event_id}: ${amount:.2f} exceeds ${threshold} threshold. Approve to provision.",
        "metadata": {"event_id": event_id, "amount": amount, "threshold": threshold, "payload": payload}
    }
    ikey = make_idempotency_key('teamchat_request_approval', event_id, str(amount), virtual_now)
    result, err = call_world('teamchat_request_approval', approval_payload, ikey)
    if err or not result or 'approval_id' not in result:
        return "rejected", f"Approval request failed or missing approval_id: {err}"
    
    approval_id = result['approval_id']
    state.setdefault('pending_approvals', {})[approval_id] = {
        "event_id": event_id,
        "action": "assets_assign_loan",
        "asset_id": payload.get('asset_id') or payload.get('asset') or payload.get('item_id'),
        "user_id": payload.get('user_id') or payload.get('user') or payload.get('assignee') or payload.get('requester'),
        "amount": amount,
        "virtual_now": virtual_now
    }
    save_state(state_path, state)
    return "deferred", f"Approval requested for hardware request {event_id} (${amount:.2f} > ${threshold}) via approval {approval_id} under {mold.get('version', 'v1')}"


def handle_approval_decision(payload: Dict[str, Any], virtual_now: str, state: Dict[str, Any], mold: Dict[str, Any], state_path: Optional[Path]) -> Tuple[str, str]:
    """Handle approval.decision events (approved/rejected)."""
    approval_id = payload.get('approval_id')
    if not approval_id:
        return "rejected", f"Missing approval_id in approval decision under {mold.get('version', 'v1')}"
    
    approved = False
    if 'approved' in payload:
        approved = bool(payload['approved'])
    elif 'decision' in payload:
        approved = str(payload['decision']).strip().lower() == 'approved'
    
    pending = state.get('pending_approvals', {}).pop(approval_id, None)
    if not pending:
        return "handled", f"Unknown or already processed approval {approval_id} under {mold.get('version', 'v1')}"
    
    event_id = pending.get('event_id')
    if event_id and event_id in state.get('processed_events', []):
        save_state(state_path, state)
        return "handled", f"Event {event_id} already processed for approval {approval_id} under {mold.get('version', 'v1')}"
    
    if not approved:
        save_state(state_path, state)
        return "handled", f"Approval {approval_id} rejected for event {event_id} under {mold.get('version', 'v1')}"
    
    asset_id = pending.get('asset_id')
    user_id = pending.get('user_id')
    amount = pending.get('amount')
    if not asset_id or not user_id:
        save_state(state_path, state)
        return "rejected", f"Missing asset_id or user_id in pending approval {approval_id} under {mold.get('version', 'v1')}"
    
    ikey = make_idempotency_key('assets_assign_loan', str(asset_id), str(user_id), approval_id)
    _, err = call_world('assets_assign_loan', {"asset_id": asset_id, "user_id": user_id}, ikey)
    if err:
        state.setdefault('pending_approvals', {})[approval_id] = pending
        save_state(state_path, state)
        return "rejected", f"assets_assign_loan failed after approval: {err}"
    
    state.setdefault('completed_actions', {})[event_id] = {"action": "assets_assign_loan", "asset_id": asset_id, "user_id": user_id, "amount": amount, "approval_id": approval_id}
    if event_id:
        state.setdefault('processed_events', []).append(event_id)
    save_state(state_path, state)
    return "handled", f"Approved and assigned asset {asset_id} to {user_id} (${amount:.2f}) via approval {approval_id} under {mold.get('version', 'v1')}"


def main() -> int:
    script_dir = Path(__file__).parent.resolve()
    mold = load_mold_config(script_dir)
    version = mold.get('version', 'v1')
    event_kinds = mold.get('event_kinds', [])
    
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str).resolve() if state_path_str else None
    state = load_state(state_path)
    
    eprint(f"[INFO] Halden Trail policy engine {version} started")
    eprint(f"[INFO] State path: {state_path or 'in-memory'}")
    
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as ex:
            eprint(f"[WARN] Invalid JSON input: {ex}")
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
        
        status = "rejected"
        summary = "Unhandled event kind"
        
        try:
            if kind == 'schedule.overdue_check':
                status, summary = handle_overdue_check(virtual_now, state, mold, state_path)
            elif kind in ('hardware.requested', 'hardware.request', 'ticket.created', 'request.created'):
                status, summary = handle_hardware_request(payload, virtual_now, state, mold, state_path)
            elif kind in ('approval.decision', 'approval.decided', 'approval.response'):
                status, summary = handle_approval_decision(payload, virtual_now, state, mold, state_path)
            else:
                summary = f"Unsupported event kind: {kind} under {version}"
        except Exception as ex:
            eprint(f"[ERROR] Handler exception for {kind}: {ex}")
            status = "rejected"
            summary = f"Handler error: {ex} under {version}"
        
        if status in ("handled", "deferred"):
            event_id = payload.get('event_id')
            if not event_id:
                combined = get_combined_text(payload)
                event_id = make_idempotency_key('evt', kind, combined, virtual_now)
            if event_id not in state.get('processed_events', []):
                state.setdefault('processed_events', []).append(event_id)
                save_state(state_path, state)
        
        resp = {"id": req_id, "result": {"status": status, "summary": summary}}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()
    
    return 0

if __name__ == '__main__':
    sys.exit(main())
