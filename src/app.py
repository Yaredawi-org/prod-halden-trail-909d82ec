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
    """Parse YYYY-MM-DD or full ISO UTC timestamp to date."""
    if not s:
        return None
    s = s.strip()
    try:
        if 'T' in s:
            dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.date()
        return datetime.strptime(s, '%Y-%m-%d').date()
    except Exception as ex:
        eprint(f'[date-parse-error] {s}: {ex}')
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


def get_body_text(payload: Dict) -> str:
    """Combine common body aliases with subject."""
    for key in ('message', 'description', 'body', 'text', 'subject'):
        val = payload.get(key)
        if val:
            return str(val)
    return ''


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Deterministic SHA-256 key including tool name."""
    data = '|'.join([tool_name] + [str(p) for p in parts])
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def load_mold(script_dir: Path) -> Dict:
    mold_path = script_dir / 'mold.json'
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)


def load_state(state_path: Optional[Path]) -> Dict:
    if state_path and state_path.exists():
        try:
            with state_path.open('r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as ex:
            eprint(f'[state-load-error] {ex}')
    return {'processed_events': [], 'pending_approvals': {}, 'completed_actions': [], 'event_counter': 0}


def save_state(state: Dict, state_path: Optional[Path]) -> None:
    if not state_path:
        return
    tmp = state_path.with_suffix('.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        tmp.replace(state_path)
    except Exception as ex:
        eprint(f'[state-save-error] {ex}')


def world_call(tool_name: str, arguments: Dict, idempotency_key: Optional[str]) -> Tuple[Optional[Dict], Optional[str]]:
    req = {
        'id': make_idempotency_key('world.call', tool_name, idempotency_key or ''),
        'method': 'world.call',
        'params': {
            'tool_name': tool_name,
            'arguments': arguments,
            'idempotency_key': idempotency_key
        }
    }
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, 'EOF on world.call response'
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as ex:
        return None, f'Invalid JSON from world: {ex}'
    if 'error' in resp:
        return None, resp['error']
    return resp.get('result'), None


def handle_ticket_created(payload: Dict, virtual_now: date, mold: Dict, state: Dict, state_path: Optional[Path]) -> Tuple[str, str, List[str]]:
    """Returns (status, summary, applied_rule_ids)."""
    ticket_id = payload.get('ticket_id') or payload.get('id')
    if not ticket_id:
        return 'rejected', 'Missing ticket_id', []
    
    event_id = payload.get('event_id') or f'evt-{ticket_id}'
    if event_id in state['processed_events']:
        return 'handled', f'Duplicate event {event_id} ignored (v{mold["version"]})', []
    
    subject = str(payload.get('subject', '')).lower()
    body = get_body_text(payload).lower()
    combined = f'{subject} {body}'
    
    loan_duration = payload.get('loan_duration_days')
    if loan_duration is None:
        try:
            loan_duration = int(payload.get('duration_days', 0))
        except (TypeError, ValueError):
            loan_duration = 0
    
    loan_amount = payload.get('loan_amount_usd') or payload.get('amount_usd')
    if loan_amount is None:
        loan_amount = extract_amount(combined)
    
    is_equipment_loan = any(kw in combined for kw in ('equipment loan', 'loan equipment', 'borrow equipment'))
    is_hardware_request = any(kw in combined for kw in ('hardware request', 'request hardware', 'hardware loan'))
    
    max_days = mold['policy_params']['standard_loan_max_days']
    threshold = mold['policy_params']['hardware_approval_threshold_usd']
    channel = mold['policy_params']['approval_channel']
    
    applied_rules = []
    
    if is_equipment_loan and loan_duration and loan_duration <= max_days and loan_amount is not None and loan_amount <= threshold:
        applied_rules.append('auto_approve_standard_loan')
        idem = make_idempotency_key('assets_assign_loan', ticket_id, str(loan_duration), str(loan_amount))
        res, err = world_call('assets_assign_loan', {
            'ticket_id': ticket_id,
            'loan_duration_days': loan_duration,
            'loan_amount_usd': loan_amount
        }, idem)
        if err:
            return 'rejected', f'assets_assign_loan failed: {err}', applied_rules
        
        world_call('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'resolved'}, make_idempotency_key('helpdesk_set_status', ticket_id, 'resolved'))
        world_call('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Your equipment loan request has been auto-approved for {loan_duration} days (${loan_amount:.2f}). (auto_approve_standard_loan) under v{mold["version"]}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'auto_approve'))
        
        state['processed_events'].append(event_id)
        state['completed_actions'].append({'event_id': event_id, 'rule': 'auto_approve_standard_loan', 'ticket_id': ticket_id})
        save_state(state, state_path)
        return 'handled', f'Completed ticket.created (auto_approve_standard_loan) under v{mold["version"]}', applied_rules
    
    if is_hardware_request and loan_amount is not None and loan_amount > threshold:
        applied_rules.append('request_approval_high_value_hardware')
        idem = make_idempotency_key('teamchat_request_approval', ticket_id, str(loan_amount))
        res, err = world_call('teamchat_request_approval', {
            'channel': channel,
            'message': f'Hardware request {ticket_id} requires approval: ${loan_amount:.2f} exceeds ${threshold} threshold. Duration: {loan_duration or "unknown"} days.',
            'approval_type': 'hardware_loan',
            'reference_id': ticket_id
        }, idem)
        if err or not res or 'approval_id' not in res:
            return 'rejected', f'Approval request failed: {err or "no approval_id"}', applied_rules
        
        approval_id = res['approval_id']
        state['pending_approvals'][approval_id] = {
            'ticket_id': ticket_id,
            'loan_duration_days': loan_duration,
            'loan_amount_usd': loan_amount,
            'event_id': event_id
        }
        state['processed_events'].append(event_id)
        save_state(state, state_path)
        return 'deferred', f'Completed ticket.created (request_approval_high_value_hardware) under v{mold["version"]}', applied_rules
    
    if loan_amount is None and (is_equipment_loan or is_hardware_request):
        world_call('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': 'Please specify the loan amount in USD (e.g., $250) to proceed.'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'ask_amount'))
        state['processed_events'].append(event_id)
        save_state(state, state_path)
        return 'deferred', f'Awaiting loan amount for {ticket_id} under v{mold["version"]}', []
    
    return 'rejected', f'No matching rule for ticket {ticket_id} under v{mold["version"]}', []


def handle_approval_decided(payload: Dict, virtual_now: date, mold: Dict, state: Dict, state_path: Optional[Path]) -> Tuple[str, str, List[str]]:
    approval_id = payload.get('approval_id')
    if not approval_id:
        return 'rejected', 'Missing approval_id', []
    
    event_id = payload.get('event_id') or f'approval-{approval_id}'
    if event_id in state['processed_events']:
        return 'handled', f'Duplicate approval event {event_id} ignored (v{mold["version"]})', []
    
    approved = payload.get('approved')
    if approved is None:
        decision = str(payload.get('decision', '')).lower()
        approved = decision == 'approved'
    
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return 'handled', f'Unknown or already processed approval {approval_id} (v{mold["version"]})', []
    
    applied_rules = []
    if approved:
        applied_rules.append('request_approval_high_value_hardware')
        ticket_id = pending['ticket_id']
        loan_duration = pending['loan_duration_days']
        loan_amount = pending['loan_amount_usd']
        
        idem = make_idempotency_key('assets_assign_loan', ticket_id, str(loan_duration), str(loan_amount))
        res, err = world_call('assets_assign_loan', {
            'ticket_id': ticket_id,
            'loan_duration_days': loan_duration,
            'loan_amount_usd': loan_amount
        }, idem)
        if err:
            return 'rejected', f'assets_assign_loan failed after approval: {err}', applied_rules
        
        world_call('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'approved'}, make_idempotency_key('helpdesk_set_status', ticket_id, 'approved'))
        world_call('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Your hardware loan request has been approved for {loan_duration} days (${loan_amount:.2f}). (request_approval_high_value_hardware) under v{mold["version"]}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'approved'))
        
        state['completed_actions'].append({'event_id': event_id, 'rule': 'request_approval_high_value_hardware', 'ticket_id': ticket_id, 'approval_id': approval_id})
    else:
        ticket_id = pending['ticket_id']
        world_call('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'rejected'}, make_idempotency_key('helpdesk_set_status', ticket_id, 'rejected'))
        world_call('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': 'Your hardware loan request was not approved.'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'rejected'))
    
    state['processed_events'].append(event_id)
    save_state(state, state_path)
    return 'handled', f'Completed approval.decided under v{mold["version"]}', applied_rules


def handle_schedule_overdue_check(payload: Dict, virtual_now: date, mold: Dict, state: Dict, state_path: Optional[Path]) -> Tuple[str, str, List[str]]:
    applied_rules = ['daily_overdue_loan_flagging']
    res, err = world_call('loans_list_active', {}, None)
    if err or not res:
        return 'rejected', f'loans_list_active failed: {err or "empty"}', applied_rules
    
    loans = []
    for key in ('loans', 'records', 'items', 'data'):
        val = res.get(key)
        if isinstance(val, list):
            loans = val
            break
        if isinstance(val, dict):
            loans = list(val.values())
            break
    
    max_days = mold['policy_params']['standard_loan_max_days']
    channel = mold['policy_params']['approval_channel']
    overdue = []
    
    for loan in loans:
        start_str = loan.get('loan_start_date') or loan.get('start_date')
        start_date = parse_date_flexible(start_str) if start_str else None
        if not start_date:
            continue
        due_date = start_date + timedelta(days=max_days)
        if due_date < virtual_now:
            overdue.append({
                'loan_id': loan.get('loan_id') or loan.get('id'),
                'asset_id': loan.get('asset_id'),
                'user_id': loan.get('user_id'),
                'start_date': start_str,
                'days_overdue': (virtual_now - due_date).days
            })
    
    if overdue:
        lines = [f'Overdue loans as of {virtual_now.isoformat()} (policy: {max_days} days):']
        for o in overdue:
            lines.append(f"  - Loan {o['loan_id']}: asset {o['asset_id']}, user {o['user_id']}, started {o['start_date']}, {o['days_overdue']} days overdue")
        message = '\n'.join(lines)
    else:
        message = f'No overdue loans as of {virtual_now.isoformat()} (policy: {max_days} days).'
    
    world_call('teamchat_post', {'channel': channel, 'message': message}, make_idempotency_key('teamchat_post', 'overdue', virtual_now.isoformat()))
    
    event_id = payload.get('event_id') or f'schedule-overdue-{virtual_now.isoformat()}'
    state['processed_events'].append(event_id)
    state['completed_actions'].append({'event_id': event_id, 'rule': 'daily_overdue_loan_flagging', 'overdue_count': len(overdue)})
    save_state(state, state_path)
    return 'handled', f'Completed schedule.overdue_check (daily_overdue_loan_flagging) under v{mold["version"]}', applied_rules


def main() -> None:
    script_dir = Path(__file__).parent
    mold = load_mold(script_dir)
    
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str) if state_path_str else None
    state = load_state(state_path)
    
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
            eprint(f'[json-decode-error] {ex}')
            continue
        
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params', {})
        
        if method == 'health':
            resp = {'id': req_id, 'result': {'ok': True, 'version': mold['version']}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            resp = {'id': req_id, 'error': f'Unknown method: {method}'}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get('kind', '')
        virtual_now_str = params.get('virtual_now', '')
        payload = params.get('payload', {})
        
        virtual_now = parse_date_flexible(virtual_now_str) or date.today()
        
        try:
            if kind == 'ticket.created':
                status, summary, applied = handle_ticket_created(payload, virtual_now, mold, state, state_path)
            elif kind == 'approval.decided':
                status, summary, applied = handle_approval_decided(payload, virtual_now, mold, state, state_path)
            elif kind == 'schedule.overdue_check':
                status, summary, applied = handle_schedule_overdue_check(payload, virtual_now, mold, state, state_path)
            else:
                status, summary, applied = 'rejected', f'Unknown event kind: {kind}', []
        except Exception as ex:
            eprint(f'[handler-error] {ex}')
            status, summary, applied = 'rejected', f'Handler error: {ex}', []
        
        resp = {'id': req_id, 'result': {'status': status, 'summary': summary}}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()


if __name__ == '__main__':
    main()
