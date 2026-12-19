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


def parse_date_flexible(s: str) -> Optional[datetime.date]:
    if not s:
        return None
    s = s.strip()
    try:
        if 'T' in s:
            dt = datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.date()
        else:
            return datetime.date.fromisoformat(s)
    except Exception as ex:
        eprint(f"[date-parse-error] {s}: {ex}")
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


def get_amount(payload: Dict[str, Any]) -> Optional[float]:
    for key in ('amount', 'amount_usd', 'value', 'cost', 'price'):
        v = payload.get(key)
        if v is not None:
            try:
                return float(v)
            except (ValueError, TypeError):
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
    base = '|'.join([tool_name] + list(parts))
    return hashlib.sha256(base.encode()).hexdigest()[:32]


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
            eprint(f"[state-load-error] {ex}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def save_state(state_path: Optional[Path], state: Dict[str, Any]) -> None:
    if not state_path:
        return
    tmp = state_path.with_suffix(state_path.suffix + '.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        tmp.replace(state_path)
    except Exception as ex:
        eprint(f"[state-save-error] {ex}")
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    cid = make_idempotency_key('call', tool_name, idempotency_key or 'none')
    req = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world.call response"
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as ex:
        return None, f"invalid JSON from world.call: {ex}"
    if 'error' in resp:
        return None, resp['error']
    return resp.get('result'), None


def handle_overdue_check(virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    policy = mold.get('policy_params', {})
    loan_duration = int(policy.get('loan_duration_days', 14))
    approval_channel = policy.get('approval_channel', '#it-ops')
    vnow_date = parse_date_flexible(virtual_now)
    if not vnow_date:
        return {"status": "rejected", "summary": f"Invalid virtual_now: {virtual_now} (RULE-001) under {mold.get('version', 'v1')}"}
    
    result, err = world_call('loans_list_active', {}, None)
    if err:
        return {"status": "rejected", "summary": f"loans_list_active failed: {err} (RULE-001) under {mold.get('version', 'v1')}"}
    
    loans = []
    if isinstance(result, dict):
        for key in ('loans', 'records', 'items', 'data'):
            val = result.get(key)
            if isinstance(val, list):
                loans = val
                break
            elif isinstance(val, dict) and val:
                loans = list(val.values())
                break
    elif isinstance(result, list):
        loans = result
    
    overdue_count = 0
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        loan_id = loan.get('loan_id') or loan.get('id')
        start_str = loan.get('start_date') or loan.get('loan_date') or loan.get('created_at')
        if not loan_id or not start_str:
            continue
        start_date = parse_date_flexible(start_str)
        if not start_date:
            continue
        age = (vnow_date - start_date).days
        if age > loan_duration:
            msg = f"OVERDUE LOAN: {loan_id} (age {age} days, limit {loan_duration} days)"
            world_call('teamchat_post', {"channel": approval_channel, "message": msg}, make_idempotency_key('teamchat_post', loan_id, virtual_now))
            overdue_count += 1
    
    if overdue_count == 0:
        return {"status": "handled", "summary": f"No overdue loans found (RULE-001) under {mold.get('version', 'v1')}"}
    return {"status": "handled", "summary": f"Posted {overdue_count} overdue loan(s) to {approval_channel} (RULE-001) under {mold.get('version', 'v1')}"}


def handle_hardware_request(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    policy = mold.get('policy_params', {})
    threshold = float(policy.get('hardware_approval_threshold_usd', 300))
    approval_channel = policy.get('approval_channel', '#it-ops')
    
    amount = get_amount(payload)
    if amount is None:
        return {"status": "rejected", "summary": f"Missing amount for hardware request (RULE-002) under {mold.get('version', 'v1')}"}
    
    if amount <= threshold:
        asset_id = payload.get('asset_id') or payload.get('hardware_id') or payload.get('item_id')
        user_id = payload.get('user_id') or payload.get('requester_id') or payload.get('employee_id')
        if not asset_id or not user_id:
            return {"status": "rejected", "summary": f"Missing asset_id or user_id for hardware request (RULE-002) under {mold.get('version', 'v1')}"}
        result, err = world_call('assets_assign_loan', {"asset_id": asset_id, "user_id": user_id}, make_idempotency_key('assets_assign_loan', asset_id, user_id, virtual_now))
        if err:
            return {"status": "rejected", "summary": f"assets_assign_loan failed: {err} (RULE-002) under {mold.get('version', 'v1')}"}
        return {"status": "handled", "summary": f"Hardware request ${amount:.2f} <= ${threshold:.2f}, auto-assigned (RULE-002) under {mold.get('version', 'v1')}"}
    
    request_id = payload.get('request_id') or payload.get('ticket_id') or payload.get('id')
    if not request_id:
        return {"status": "rejected", "summary": f"Missing request_id for approval (RULE-002) under {mold.get('version', 'v1')}"}
    
    msg = f"Hardware request {request_id} for ${amount:.2f} exceeds ${threshold:.2f} threshold. Approve to provision."
    result, err = world_call('teamchat_request_approval', {"channel": approval_channel, "message": msg, "request_id": request_id}, make_idempotency_key('teamchat_request_approval', request_id, virtual_now))
    if err:
        return {"status": "rejected", "summary": f"teamchat_request_approval failed: {err} (RULE-002) under {mold.get('version', 'v1')}"}
    
    approval_id = result.get('approval_id') if isinstance(result, dict) else None
    if not approval_id:
        return {"status": "rejected", "summary": f"Approval request returned no approval_id (RULE-002) under {mold.get('version', 'v1')}"}
    
    state['pending_approvals'][approval_id] = {
        "request_id": request_id,
        "amount": amount,
        "asset_id": payload.get('asset_id') or payload.get('hardware_id') or payload.get('item_id'),
        "user_id": payload.get('user_id') or payload.get('requester_id') or payload.get('employee_id'),
        "virtual_now": virtual_now,
        "rule_id": "RULE-002"
    }
    save_state(state_path, state)
    return {"status": "deferred", "summary": f"Hardware request ${amount:.2f} > ${threshold:.2f}, approval {approval_id} requested (RULE-002) under {mold.get('version', 'v1')}"}


def handle_approval_decision(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    approval_id = payload.get('approval_id')
    if not approval_id:
        return {"status": "rejected", "summary": f"Missing approval_id in decision event under {mold.get('version', 'v1')}"}
    
    approved = False
    if 'approved' in payload:
        approved = bool(payload['approved'])
    elif 'decision' in payload:
        approved = str(payload['decision']).strip().lower() == 'approved'
    
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"Unknown or already-processed approval {approval_id} under {mold.get('version', 'v1')}"}
    
    save_state(state_path, state)
    
    if not approved:
        return {"status": "handled", "summary": f"Approval {approval_id} rejected (RULE-002) under {mold.get('version', 'v1')}"}
    
    asset_id = pending.get('asset_id')
    user_id = pending.get('user_id')
    if not asset_id or not user_id:
        return {"status": "rejected", "summary": f"Missing asset_id or user_id in pending approval {approval_id} (RULE-002) under {mold.get('version', 'v1')}"}
    
    result, err = world_call('assets_assign_loan', {"asset_id": asset_id, "user_id": user_id}, make_idempotency_key('assets_assign_loan', asset_id, user_id, pending['virtual_now']))
    if err:
        return {"status": "rejected", "summary": f"assets_assign_loan failed after approval: {err} (RULE-002) under {mold.get('version', 'v1')}"}
    
    return {"status": "handled", "summary": f"Approval {approval_id} granted, hardware assigned (RULE-002) under {mold.get('version', 'v1')}"}


def main() -> int:
    script_dir = Path(__file__).parent.resolve()
    mold = load_mold(script_dir)
    version = mold.get('version', 'v1')
    
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str).resolve() if state_path_str else None
    state = load_state(state_path)
    
    event_kinds = set(mold.get('event_kinds', []))
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as ex:
            eprint(f"[json-decode-error] {ex}")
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
        
        event_id = payload.get('event_id')
        if not event_id:
            event_id = make_idempotency_key('event', kind, virtual_now, json.dumps(payload, sort_keys=True, separators=(',', ':')))
        
        if event_id in state['processed_events']:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event_id {event_id} ignored under {version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        try:
            if kind == 'schedule.overdue_check':
                result = handle_overdue_check(virtual_now, mold, state, state_path)
            elif kind in ('hardware.requested', 'hardware.request.created', 'ticket.created') and get_amount(payload) is not None:
                result = handle_hardware_request(payload, virtual_now, mold, state, state_path)
            elif kind in ('approval.decided', 'approval.decision', 'approval.response'):
                result = handle_approval_decision(payload, virtual_now, mold, state, state_path)
            else:
                result = {"status": "handled", "summary": f"Unhandled event kind {kind} under {version}"}
        except Exception as ex:
            eprint(f"[handler-error] {ex}")
            result = {"status": "rejected", "summary": f"Handler error: {ex} under {version}"}
        
        if result.get('status') in ('handled', 'deferred'):
            state['processed_events'].append(event_id)
            if len(state['processed_events']) > 10000:
                state['processed_events'] = state['processed_events'][-5000:]
            save_state(state_path, state)
        
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()
    
    return 0

if __name__ == '__main__':
    sys.exit(main())
