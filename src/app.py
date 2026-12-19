import json
import os
import sys
import hashlib
import re
from datetime import datetime, date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def log_debug(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def parse_date_flexible(s: str) -> Optional[date]:
    """Parse YYYY-MM-DD or ISO timestamp to date. Returns None on failure."""
    if not s:
        return None
    s = s.strip()
    try:
        if 'T' in s:
            dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.date()
        return datetime.strptime(s, '%Y-%m-%d').date()
    except Exception as e:
        log_debug(f'[date-parse-error] {s}: {e}')
        return None


def extract_amount(text: str) -> Optional[float]:
    """Extract first $amount from text, return as float rounded to 2 decimals."""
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
    """Combine common body aliases with subject for text search."""
    parts = []
    for key in ('message', 'description', 'body', 'text', 'subject'):
        val = payload.get(key)
        if val:
            parts.append(str(val))
    return ' '.join(parts)


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Deterministic SHA-256 key including tool_name."""
    data = '|'.join([tool_name] + list(parts))
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def load_mold(script_dir: Path) -> Dict[str, Any]:
    mold_path = script_dir / 'mold.json'
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)


def load_state(state_path: Optional[str]) -> Dict[str, Any]:
    if state_path and os.path.exists(state_path):
        try:
            with open(state_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            log_debug(f'[state-load-error] {e}')
    return {
        'processed_events': [],
        'pending_approvals': {},
        'completed_actions': {},
        'monotonic_counter': 0
    }


def save_state(state: Dict[str, Any], state_path: Optional[str]) -> None:
    if not state_path:
        return
    tmp = state_path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        os.replace(tmp, state_path)
    except Exception as e:
        log_debug(f'[state-save-error] {e}')
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def next_monotonic_id(state: Dict[str, Any]) -> str:
    state['monotonic_counter'] = state.get('monotonic_counter', 0) + 1
    return f'evt-{state["monotonic_counter"]:06d}'


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Send world.call, read one response line. Returns (result_dict, error_str)."""
    cid = make_idempotency_key('world.call', tool_name, idempotency_key or 'none')
    req = {
        'id': cid,
        'method': 'world.call',
        'params': {
            'tool_name': tool_name,
            'arguments': arguments,
            'idempotency_key': idempotency_key
        }
    }
    print(json.dumps(req, separators=(',', ':')), flush=True)
    line = sys.stdin.readline()
    if not line:
        return None, 'EOF on world.call response'
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as e:
        return None, f'Invalid JSON response: {e}'
    if 'error' in resp:
        return None, resp['error']
    return resp.get('result'), None


def handle_overdue_check(virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, List[str]]:
    """RULE-001: Daily equipment loan overdue detection."""
    loan_duration = mold.get('policy_params', {}).get('loan_duration_days', 14)
    approval_channel = mold.get('policy_params', {}).get('approval_channel', '#it-ops')
    virtual_date = parse_date_flexible(virtual_now)
    if not virtual_date:
        return 'rejected', ['Invalid virtual_now date']
    
    result, err = world_call('loans_list_active', {}, None)
    if err:
        return 'rejected', [f'loans_list_active failed: {err}']
    
    loans = []
    if isinstance(result, dict):
        for key in ('loans', 'records', 'items', 'data'):
            if key in result and isinstance(result[key], list):
                loans = result[key]
                break
        if not loans and result:
            loans = [result]
    elif isinstance(result, list):
        loans = result
    
    overdue_msgs = []
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        loan_id = loan.get('loan_id') or loan.get('id')
        start_date_str = loan.get('start_date') or loan.get('loan_date') or loan.get('created_at')
        if not loan_id or not start_date_str:
            continue
        start_date = parse_date_flexible(str(start_date_str))
        if not start_date:
            continue
        age = (virtual_date - start_date).days
        if age > loan_duration:
            asset = loan.get('asset_id') or loan.get('asset') or 'unknown'
            user = loan.get('user_id') or loan.get('user') or 'unknown'
            msg = f'Overdue loan {loan_id}: asset {asset} loaned to {user} on {start_date_str} ({age} days, limit {loan_duration})'
            overdue_msgs.append(msg)
            ik = make_idempotency_key('teamchat_post', loan_id, virtual_now)
            world_call('teamchat_post', {'channel': approval_channel, 'message': msg}, ik)
    
    if overdue_msgs:
        return 'handled', [f'Posted {len(overdue_msgs)} overdue loan(s) to {approval_channel}']
    return 'handled', ['No overdue loans found']


def handle_hardware_request(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, List[str]]:
    """RULE-002: Hardware request approval gating."""
    threshold = mold.get('policy_params', {}).get('hardware_approval_threshold_usd', 300)
    approval_channel = mold.get('policy_params', {}).get('approval_channel', '#it-ops')
    
    amount = None
    for key in ('amount', 'amount_usd', 'requested_amount', 'cost', 'price'):
        val = payload.get(key)
        if val is not None:
            try:
                amount = round(float(val), 2)
                break
            except (ValueError, TypeError):
                pass
    if amount is None:
        body = get_body_text(payload)
        amount = extract_amount(body)
    
    if amount is None:
        return 'deferred', ['Missing amount for hardware request; cannot evaluate approval threshold']
    
    if amount <= threshold:
        asset_id = payload.get('asset_id') or payload.get('asset')
        user_id = payload.get('user_id') or payload.get('user') or payload.get('requester')
        if not asset_id or not user_id:
            return 'deferred', ['Missing asset_id or user_id for loan assignment']
        ik = make_idempotency_key('assets_assign_loan', asset_id, user_id, str(amount))
        result, err = world_call('assets_assign_loan', {'asset_id': asset_id, 'user_id': user_id}, ik)
        if err:
            return 'rejected', [f'assets_assign_loan failed: {err}']
        return 'handled', [f'Assigned loan for asset {asset_id} to {user_id} (amount ${amount:.2f} <= ${threshold})']
    
    requester = payload.get('user_id') or payload.get('user') or payload.get('requester') or 'unknown'
    asset_id = payload.get('asset_id') or payload.get('asset') or 'unspecified'
    reason = payload.get('reason') or payload.get('justification') or get_body_text(payload) or 'No reason provided'
    
    approval_msg = f'Hardware request approval required: {requester} requests asset {asset_id} (${amount:.2f}) - {reason}'
    ik = make_idempotency_key('teamchat_request_approval', requester, asset_id, str(amount), virtual_now)
    result, err = world_call('teamchat_request_approval', {
        'channel': approval_channel,
        'message': approval_msg,
        'requester': requester,
        'amount_usd': amount
    }, ik)
    
    if err:
        return 'rejected', [f'teamchat_request_approval failed: {err}']
    
    approval_id = None
    if isinstance(result, dict):
        approval_id = result.get('approval_id') or result.get('id')
    
    if not approval_id:
        return 'rejected', ['Approval request did not return approval_id']
    
    state['pending_approvals'][approval_id] = {
        'action': 'assets_assign_loan',
        'arguments': {'asset_id': asset_id, 'user_id': requester},
        'idempotency_key': make_idempotency_key('assets_assign_loan', asset_id, requester, str(amount)),
        'amount': amount,
        'requester': requester,
        'asset_id': asset_id
    }
    
    return 'deferred', [f'Approval requested (ID: {approval_id}) for ${amount:.2f} > ${threshold}']


def handle_approval_decision(payload: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, List[str]]:
    """Handle approval.decision events."""
    approval_id = payload.get('approval_id') or payload.get('id')
    if not approval_id:
        return 'rejected', ['Missing approval_id in decision event']
    
    approved = False
    if 'approved' in payload:
        approved = bool(payload['approved'])
    elif 'decision' in payload:
        approved = str(payload['decision']).strip().lower() == 'approved'
    
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return 'handled', [f'No pending action for approval_id {approval_id} (already processed or unknown)']
    
    event_id = payload.get('event_id')
    if event_id:
        dedup_key = f'approval:{approval_id}:{event_id}'
        if dedup_key in state['completed_actions']:
            return 'handled', [f'Duplicate approval decision {event_id} for {approval_id}']
        state['completed_actions'][dedup_key] = True
    
    if not approved:
        requester = pending.get('requester', 'unknown')
        asset_id = pending.get('asset_id', 'unknown')
        amount = pending.get('amount', 0)
        ik = make_idempotency_key('teamchat_post', 'rejected', approval_id)
        world_call('teamchat_post', {
            'channel': mold.get('policy_params', {}).get('approval_channel', '#it-ops'),
            'message': f'Hardware request REJECTED: {requester} request for asset {asset_id} (${amount:.2f}) was not approved.'
        }, ik)
        return 'handled', [f'Approval {approval_id} rejected; requester notified']
    
    action = pending.get('action')
    args = pending.get('arguments', {})
    ik = pending.get('idempotency_key')
    if action == 'assets_assign_loan' and args:
        result, err = world_call(action, args, ik)
        if err:
            return 'rejected', [f'{action} failed after approval: {err}']
        return 'handled', [f'Approved loan assigned: {args.get("asset_id")} to {args.get("user_id")}']
    
    return 'rejected', [f'Unknown approved action: {action}']


def classify_and_handle(kind: str, payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, List[str]]:
    """Route event to appropriate handler."""
    if kind == 'schedule.overdue_check':
        return handle_overdue_check(virtual_now, mold, state)
    
    if kind in ('ticket.created', 'request.created', 'hardware.requested', 'asset.requested'):
        return handle_hardware_request(payload, virtual_now, mold, state)
    
    if kind in ('approval.decision', 'approval.decided', 'approval.response'):
        return handle_approval_decision(payload, mold, state)
    
    return 'rejected', [f'Unsupported event kind: {kind}']


def main() -> None:
    script_dir = Path(__file__).parent.resolve()
    mold = load_mold(script_dir)
    version = mold.get('version', 'v1')
    
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    state = load_state(state_path)
    
    log_debug(f'[startup] version={version} state_path={state_path or "memory"}')
    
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
            log_debug(f'[json-decode-error] {e}')
            continue
        
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params', {}) or {}
        
        if method == 'health':
            resp = {'id': req_id, 'result': {'ok': True, 'version': version}}
            print(json.dumps(resp, separators=(',', ':')), flush=True)
            continue
        
        if method != 'deliver':
            resp = {'id': req_id, 'result': {'status': 'rejected', 'summary': f'Unknown method: {method}'}}
            print(json.dumps(resp, separators=(',', ':')), flush=True)
            continue
        
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload', {}) or {}
        
        event_id = payload.get('event_id')
        if not event_id:
            event_id = next_monotonic_id(state)
        
        if event_id in state['processed_events']:
            resp = {'id': req_id, 'result': {'status': 'handled', 'summary': f'Duplicate event_id {event_id} ignored'}}
            print(json.dumps(resp, separators=(',', ':')), flush=True)
            continue
        
        try:
            status, details = classify_and_handle(kind, payload, virtual_now, mold, state)
            state['processed_events'].append(event_id)
            if len(state['processed_events']) > 10000:
                state['processed_events'] = state['processed_events'][-5000:]
            summary = '; '.join(details) + f' (RULE-001/RULE-002) under {version}'
            resp = {'id': req_id, 'result': {'status': status, 'summary': summary}}
        except Exception as e:
            log_debug(f'[handler-error] {e}')
            resp = {'id': req_id, 'result': {'status': 'rejected', 'summary': f'Internal error: {e}'}}
        
        print(json.dumps(resp, separators=(',', ':')), flush=True)
        save_state(state, state_path)


if __name__ == '__main__':
    main()
