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
    """Parse YYYY-MM-DD or full ISO UTC timestamp to date."""
    if not date_str:
        return None
    try:
        return datetime.date.fromisoformat(date_str[:10])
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
        except Exception:
            return None
    return None


def get_amount_from_payload(payload: Dict[str, Any]) -> Optional[float]:
    """Read amount from structured fields first, then free text."""
    for key in ('amount', 'amount_usd', 'requested_amount', 'cost', 'price'):
        val = payload.get(key)
        if val is not None:
            try:
                return round(float(val), 2)
            except Exception:
                pass
    combined = ' '.join(filter(None, [
        str(payload.get('subject', '')),
        str(payload.get('message', '')),
        str(payload.get('description', '')),
        str(payload.get('body', '')),
        str(payload.get('text', '')),
    ]))
    return extract_amount(combined)


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Deterministic SHA-256 key including tool_name."""
    data = '|'.join([tool_name] + [str(p) for p in parts])
    return hashlib.sha256(data.encode()).hexdigest()[:64]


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


def save_state_atomic(state_path: Path, state: Dict[str, Any]) -> None:
    tmp = state_path.with_suffix('.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        tmp.replace(state_path)
    except Exception as ex:
        eprint(f"[ERROR] Failed to save state to {state_path}: {ex}")
        if tmp.exists():
            try:
                tmp.unlink()
            except Exception:
                pass


def call_world(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Write world.call request, read one response line. Returns (result_dict, error_str)."""
    cid = f"wc-{tool_name}-{make_idempotency_key(tool_name, json.dumps(arguments, sort_keys=True))[:12]}"
    req = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world response"
    try:
        resp = json.loads(line)
    except Exception as ex:
        return None, f"Invalid JSON from world: {ex}"
    if 'error' in resp:
        return None, resp['error']
    return resp.get('result'), None


def list_active_loans() -> List[Dict[str, Any]]:
    """Call loans_list_active and normalize response to list of loan dicts."""
    result, err = call_world('loans_list_active', {}, None)
    if err:
        eprint(f"[ERROR] loans_list_active failed: {err}")
        return []
    if not isinstance(result, dict):
        return []
    for key in ('loans', 'records', 'items', 'data'):
        val = result.get(key)
        if isinstance(val, list):
            return val
        if isinstance(val, dict):
            return list(val.values())
    return []


def handle_overdue_check(virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    """RULE-001: Daily equipment loan overdue detection."""
    loan_duration = mold.get('policy_params', {}).get('loan_duration_days', 14)
    approval_channel = mold.get('policy_params', {}).get('approval_channel', '#it-ops')
    version = mold.get('version', 'v1')
    
    now_date = parse_date_flexible(virtual_now)
    if not now_date:
        return {"status": "rejected", "summary": f"Invalid virtual_now '{virtual_now}' (RULE-001) under {version}"}
    
    loans = list_active_loans()
    overdue_count = 0
    
    for loan in loans:
        loan_id = loan.get('loan_id') or loan.get('id')
        if not loan_id:
            continue
        start_str = loan.get('start_date') or loan.get('loan_date') or loan.get('created_at')
        start_date = parse_date_flexible(start_str) if start_str else None
        if not start_date:
            continue
        age_days = (now_date - start_date).days
        if age_days > loan_duration:
            msg = f"OVERDUE LOAN: Loan {loan_id} is {age_days} days old (threshold: {loan_duration} days). Started {start_str}."
            ikey = make_idempotency_key('teamchat_post', 'overdue', loan_id, virtual_now)
            _, err = call_world('teamchat_post', {"channel": approval_channel, "message": msg}, ikey)
            if err:
                eprint(f"[ERROR] teamchat_post for overdue loan {loan_id}: {err}")
            else:
                overdue_count += 1
    
    return {"status": "handled", "summary": f"Overdue check completed: {overdue_count} overdue loans posted to {approval_channel} (RULE-001) under {version}"}


def handle_hardware_request(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    """RULE-002: Hardware request approval gating."""
    threshold = mold.get('policy_params', {}).get('hardware_approval_threshold_usd', 300)
    approval_channel = mold.get('policy_params', {}).get('approval_channel', '#it-ops')
    version = mold.get('version', 'v1')
    
    amount = get_amount_from_payload(payload)
    if amount is None:
        return {"status": "rejected", "summary": f"Hardware request missing amount; cannot evaluate threshold (RULE-002) under {version}"}
    
    if amount <= threshold:
        user_id = payload.get('user_id') or payload.get('requester_id') or payload.get('user')
        asset_id = payload.get('asset_id') or payload.get('hardware_id') or payload.get('item_id')
        if not user_id or not asset_id:
            return {"status": "rejected", "summary": f"Hardware request below threshold but missing user_id/asset_id (RULE-002) under {version}"}
        ikey = make_idempotency_key('assets_assign_loan', asset_id, user_id, virtual_now)
        _, err = call_world('assets_assign_loan', {"asset_id": asset_id, "user_id": user_id}, ikey)
        if err:
            return {"status": "rejected", "summary": f"assets_assign_loan failed: {err} (RULE-002) under {version}"}
        return {"status": "handled", "summary": f"Hardware request ${amount:.2f} <= ${threshold:.2f}; loan assigned directly (RULE-002) under {version}"}
    
    request_id = payload.get('request_id') or payload.get('ticket_id') or payload.get('id')
    if not request_id:
        return {"status": "rejected", "summary": f"Hardware request over threshold but missing request_id (RULE-002) under {version}"}
    
    msg = f"Hardware request {request_id} for ${amount:.2f} exceeds ${threshold:.2f} threshold. Approve to provision."
    ikey = make_idempotency_key('teamchat_request_approval', request_id, virtual_now)
    result, err = call_world('teamchat_request_approval', {"channel": approval_channel, "message": msg}, ikey)
    if err or not result or not result.get('approval_id'):
        return {"status": "rejected", "summary": f"Approval request failed or missing approval_id (RULE-002) under {version}"}
    
    approval_id = result['approval_id']
    state['pending_approvals'][approval_id] = {
        "request_id": request_id,
        "amount": amount,
        "payload": payload,
        "virtual_now": virtual_now,
        "status": "pending"
    }
    if state_path:
        save_state_atomic(state_path, state)
    
    return {"status": "deferred", "summary": f"Hardware request ${amount:.2f} > ${threshold:.2f}; approval {approval_id} requested in {approval_channel} (RULE-002) under {version}"}


def handle_approval_decision(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    """Handle approval.decision events for pending hardware approvals."""
    version = mold.get('version', 'v1')
    
    approval_id = payload.get('approval_id')
    if not approval_id:
        return {"status": "rejected", "summary": f"Approval decision missing approval_id (RULE-002) under {version}"}
    
    pending = state['pending_approvals'].get(approval_id)
    if not pending:
        return {"status": "handled", "summary": f"Approval {approval_id} not found or already processed (RULE-002) under {version}"}
    
    approved = False
    if 'approved' in payload:
        approved = bool(payload['approved'])
    elif 'decision' in payload:
        approved = str(payload['decision']).strip().lower() == 'approved'
    
    if approved:
        req_payload = pending['payload']
        user_id = req_payload.get('user_id') or req_payload.get('requester_id') or req_payload.get('user')
        asset_id = req_payload.get('asset_id') or req_payload.get('hardware_id') or req_payload.get('item_id')
        if not user_id or not asset_id:
            state['pending_approvals'][approval_id]['status'] = 'failed_missing_ids'
            if state_path:
                save_state_atomic(state_path, state)
            return {"status": "rejected", "summary": f"Approved but missing user_id/asset_id for {approval_id} (RULE-002) under {version}"}
        ikey = make_idempotency_key('assets_assign_loan', asset_id, user_id, approval_id)
        _, err = call_world('assets_assign_loan', {"asset_id": asset_id, "user_id": user_id}, ikey)
        if err:
            state['pending_approvals'][approval_id]['status'] = 'failed_assign'
            if state_path:
                save_state_atomic(state_path, state)
            return {"status": "rejected", "summary": f"assets_assign_loan failed after approval: {err} (RULE-002) under {version}"}
        state['pending_approvals'][approval_id]['status'] = 'completed'
        state['completed_actions'][f"assign_{approval_id}"] = True
    else:
        state['pending_approvals'][approval_id]['status'] = 'rejected'
    
    if state_path:
        save_state_atomic(state_path, state)
    
    return {"status": "handled", "summary": f"Approval {approval_id} {'approved and loan assigned' if approved else 'rejected'} (RULE-002) under {version}"}


def main() -> int:
    script_dir = Path(__file__).parent.resolve()
    mold = load_mold(script_dir)
    
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str).resolve() if state_path_str else None
    
    if state_path:
        state = load_state(state_path)
    else:
        state = load_state(None)
    
    version = mold.get('version', 'v1')
    event_kinds = set(mold.get('event_kinds', []))
    
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as ex:
            eprint(f"[ERROR] Invalid JSON request: {ex}")
            continue
        
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params', {}) or {}
        
        if method == 'health':
            resp = {"id": req_id, "result": {"ok": True, "version": version}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method} under {version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload', {}) or {}
        
        event_id = payload.get('event_id') or f"evt-{make_idempotency_key('event', kind, virtual_now, json.dumps(payload, sort_keys=True))[:12]}"
        
        if event_id in state['processed_events']:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored under {version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        try:
            if kind == 'schedule.overdue_check':
                result = handle_overdue_check(virtual_now, mold, state, state_path)
            elif kind in ('hardware.requested', 'hardware.request.created', 'ticket.created') and (payload.get('type') == 'hardware' or 'hardware' in str(payload.get('subject', '')).lower() or get_amount_from_payload(payload) is not None):
                result = handle_hardware_request(payload, virtual_now, mold, state, state_path)
            elif kind in ('approval.decision', 'approval.decided', 'approval.response'):
                result = handle_approval_decision(payload, virtual_now, mold, state, state_path)
            else:
                result = {"status": "handled", "summary": f"Event kind '{kind}' not handled by any rule under {version}"}
        except Exception as ex:
            eprint(f"[ERROR] Handler exception for {kind}: {ex}")
            result = {"status": "rejected", "summary": f"Handler error: {ex} under {version}"}
        
        if result.get('status') in ('handled', 'deferred'):
            state['processed_events'].append(event_id)
            if state_path:
                save_state_atomic(state_path, state)
        
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()
    
    return 0


if __name__ == '__main__':
    sys.exit(main())
