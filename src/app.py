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
    """Parse YYYY-MM-DD or full ISO-8601 UTC timestamp to date."""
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


def load_mold(script_dir: Path) -> Dict[str, Any]:
    mold_path = script_dir / 'mold.json'
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)


def load_state(state_path: Optional[Path]) -> Dict[str, Any]:
    if state_path and state_path.exists():
        try:
            with state_path.open('r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            log_debug(f'state load error: {e}')
    return {'processed_events': [], 'pending_approvals': {}, 'completed_actions': {}}


def save_state(state_path: Optional[Path], state: Dict[str, Any]) -> None:
    if not state_path:
        return
    tmp = state_path.with_suffix('.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        tmp.replace(state_path)
    except Exception as e:
        log_debug(f'state save error: {e}')


def call_world(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Write world.call request, read one response line. Returns (result_dict, error_str)."""
    cid = make_idempotency_key('call', tool_name, json.dumps(arguments, sort_keys=True))
    req = {'id': cid, 'method': 'world.call', 'params': {'tool_name': tool_name, 'arguments': arguments}}
    if idempotency_key is not None:
        req['params']['idempotency_key'] = idempotency_key
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, 'EOF reading world response'
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as e:
        return None, f'invalid JSON from world: {e}'
    if 'error' in resp:
        return None, resp['error']
    return resp.get('result'), None


def handle_overdue_check(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    """Process schedule.overdue_check: list active loans, flag overdue, post to teamchat."""
    virtual_now_str = params.get('virtual_now') or mold.get('policy_params', {}).get('virtual_now') or ''
    virtual_now = parse_date_flexible(virtual_now_str)
    if not virtual_now:
        return {'status': 'rejected', 'summary': f'Invalid virtual_now: {virtual_now_str} (v1)'}
    
    loan_window = mold.get('policy_params', {}).get('loan_window_days', 14)
    approval_channel = mold.get('policy_params', {}).get('approval_channel', '#it-ops')
    
    # Call loans_list_active (read-only, no idempotency key)
    result, err = call_world('loans_list_active', {}, None)
    if err:
        return {'status': 'rejected', 'summary': f'loans_list_active failed: {err} (v1)'}
    
    loans = []
    if isinstance(result, dict):
        for key in ('records', 'items', 'loans', 'data'):
            if key in result and isinstance(result[key], list):
                loans = result[key]
                break
        if not loans:
            # maybe it's an ID-keyed object map
            for v in result.values():
                if isinstance(v, list):
                    loans = v
                    break
    elif isinstance(result, list):
        loans = result
    
    posted_ids = []
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        loan_id = loan.get('loan_id') or loan.get('id')
        start_str = loan.get('start_date') or loan.get('loan_start_date') or loan.get('created_at')
        if not loan_id or not start_str:
            continue
        start_date = parse_date_flexible(start_str)
        if not start_date:
            continue
        due_date = start_date + timedelta(days=loan_window)
        if virtual_now > due_date:
            # Overdue: post notification
            msg = f'Overdue loan {loan_id}: started {start_str}, due {due_date.isoformat()}, overdue by {(virtual_now - due_date).days} day(s) as of {virtual_now.isoformat()}'
            ikey = make_idempotency_key('teamchat_post', loan_id, virtual_now.isoformat())
            _, err = call_world('teamchat_post', {'channel': approval_channel, 'message': msg}, ikey)
            if not err:
                posted_ids.append(str(loan_id))
            else:
                log_debug(f'teamchat_post failed for {loan_id}: {err}')
    
    summary = f'Daily overdue check completed: {len(posted_ids)} overdue loan(s) flagged in {approval_channel}'
    if posted_ids:
        summary += f' [loans: {', '.join(posted_ids)}]'
    summary += ' (v1)'
    return {'status': 'handled', 'summary': summary}


def main() -> None:
    script_dir = Path(__file__).parent.resolve()
    mold = load_mold(script_dir)
    version = mold.get('version', 'v1')
    
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str).resolve() if state_path_str else None
    state = load_state(state_path)
    
    log_debug(f'Starting {version} with state_path={state_path}')
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            log_debug(f'Invalid JSON request: {e}')
            continue
        
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params', {})
        
        if method == 'health':
            resp = {'id': req_id, 'result': {'ok': True, 'version': version}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            resp = {'id': req_id, 'error': f'Unknown method: {method}'}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload', {})
        
        # Event deduplication
        event_id = payload.get('event_id') or f'{kind}:{virtual_now}:{hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]}'
        if event_id in state.get('processed_events', []):
            resp = {'id': req_id, 'result': {'status': 'handled', 'summary': f'Duplicate event {event_id} ignored (v1)'}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        result = {'status': 'rejected', 'summary': f'Unhandled kind: {kind} (v1)'}
        
        try:
            if kind == 'schedule.overdue_check':
                result = handle_overdue_check(params, mold, state, state_path)
            # No other event kinds in v1
        except Exception as e:
            log_debug(f'Handler error: {e}')
            result = {'status': 'rejected', 'summary': f'Handler error: {e} (v1)'}
        
        # Mark processed only after successful handling
        if result.get('status') in ('handled', 'deferred'):
            state.setdefault('processed_events', []).append(event_id)
            save_state(state_path, state)
        
        resp = {'id': req_id, 'result': result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()


if __name__ == '__main__':
    main()
