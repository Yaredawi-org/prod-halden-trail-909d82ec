import json
import os
import sys
import hashlib
import re
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def log_debug(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def parse_date_flexible(s: str) -> Optional[date]:
    """Parse YYYY-MM-DD or ISO8601 UTC timestamp to date."""
    if not s:
        return None
    s = s.strip()
    try:
        if 'T' in s:
            dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.date()
        return datetime.strptime(s, '%Y-%m-%d').date()
    except Exception as e:
        log_debug(f'date parse error: {e} for value: {s}')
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


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Deterministic SHA-256 key including tool_name."""
    data = '|'.join([tool_name] + list(parts))
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def read_mold() -> Dict[str, Any]:
    script_dir = Path(__file__).parent
    mold_path = script_dir / 'mold.json'
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)


def load_state(state_path: Optional[str]) -> Dict[str, Any]:
    if state_path and os.path.exists(state_path):
        try:
            with open(state_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            log_debug(f'state load error: {e}')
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
        log_debug(f'state save error: {e}')
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Write world.call to stdout, read one line response. Returns (result, error)."""
    cid = make_idempotency_key('call', tool_name, str(arguments))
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
        return None, f'invalid JSON response: {e}'
    if 'error' in resp:
        return None, resp['error']
    return resp.get('result'), None


def handle_overdue_check(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[str]) -> Dict[str, Any]:
    """Process schedule.overdue_check event."""
    virtual_now_str = params.get('virtual_now') or mold.get('policy_params', {}).get('virtual_now') or ''
    virtual_now = parse_date_flexible(virtual_now_str)
    if not virtual_now:
        return {'status': 'rejected', 'summary': f'Invalid virtual_now: {virtual_now_str}'}
    
    loan_window = mold.get('policy_params', {}).get('loan_window_days', 14)
    approval_channel = mold.get('policy_params', {}).get('approval_channel', '#it-ops')
    
    # Call loans_list_active (read-only, no idempotency key)
    result, err = world_call('loans_list_active', {}, None)
    if err:
        return {'status': 'rejected', 'summary': f'loans_list_active failed: {err}'}
    
    loans = []
    if isinstance(result, dict):
        for key in ('records', 'items', 'loans', 'data'):
            if key in result and isinstance(result[key], list):
                loans = result[key]
                break
        if not loans and result:
            # maybe it's an ID-keyed object map
            loans = list(result.values())
    elif isinstance(result, list):
        loans = result
    
    overdue_count = 0
    posted_ids = []
    
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        loan_id = loan.get('loan_id') or loan.get('id')
        start_date_str = loan.get('start_date') or loan.get('loan_start_date')
        if not loan_id or not start_date_str:
            continue
        start_date = parse_date_flexible(start_date_str)
        if not start_date:
            continue
        due_date = start_date + timedelta(days=loan_window)
        if virtual_now > due_date:
            # Overdue: post to teamchat
            msg = f'Overdue loan {loan_id}: started {start_date_str}, due {due_date.isoformat()}, overdue by {(virtual_now - due_date).days} day(s) as of {virtual_now.isoformat()}'
            ikey = make_idempotency_key('teamchat_post', loan_id, virtual_now_str)
            post_result, post_err = world_call('teamchat_post', {
                'channel': approval_channel,
                'message': msg
            }, ikey)
            if post_err:
                log_debug(f'teamchat_post failed for {loan_id}: {post_err}')
            else:
                overdue_count += 1
                posted_ids.append(loan_id)
    
    summary = f'Daily overdue check completed: {overdue_count} overdue loan(s) flagged in {approval_channel} (daily_overdue_check) under {mold.get("version", "v1")}'
    if posted_ids:
        summary += f' [loans: {', '.join(posted_ids)}]'
    return {'status': 'handled', 'summary': summary}


def main() -> None:
    mold = read_mold()
    version = mold.get('version', 'v1')
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    state = load_state(state_path)
    
    log_debug(f'Halden Trail {version} started, state_path={state_path or "memory"}')
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            log_debug(f'request JSON decode error: {e}')
            continue
        
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params', {})
        
        if method == 'health':
            resp = {
                'id': req_id,
                'result': {'ok': True, 'version': version}
            }
            print(json.dumps(resp, separators=(',', ':')), flush=True)
            continue
        
        if method != 'deliver':
            resp = {
                'id': req_id,
                'error': f'unknown method: {method}'
            }
            print(json.dumps(resp, separators=(',', ':')), flush=True)
            continue
        
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload', {})
        
        # Deduplication
        event_id = payload.get('event_id')
        if not event_id:
            # deterministic fallback
            event_id = make_idempotency_key('event', kind, virtual_now, json.dumps(payload, sort_keys=True))
        
        if event_id in state['processed_events']:
            resp = {
                'id': req_id,
                'result': {'status': 'handled', 'summary': f'Duplicate event {event_id} ignored (daily_overdue_check) under {version}'}
            }
            print(json.dumps(resp, separators=(',', ':')), flush=True)
            continue
        
        result = {'status': 'rejected', 'summary': 'Unhandled event kind'}
        
        try:
            if kind == 'schedule.overdue_check':
                result = handle_overdue_check(params, mold, state, state_path)
            else:
                result = {'status': 'rejected', 'summary': f'Unknown event kind: {kind}'}
        except Exception as e:
            log_debug(f'handler error: {e}')
            result = {'status': 'rejected', 'summary': f'Handler error: {e}'}
        
        # Mark processed only after successful handling
        if result.get('status') in ('handled', 'deferred'):
            state['processed_events'].append(event_id)
            # Keep list bounded
            if len(state['processed_events']) > 10000:
                state['processed_events'] = state['processed_events'][-5000:]
            save_state(state, state_path)
        
        resp = {
            'id': req_id,
            'result': result
        }
        print(json.dumps(resp, separators=(',', ':')), flush=True)


if __name__ == '__main__':
    main()
