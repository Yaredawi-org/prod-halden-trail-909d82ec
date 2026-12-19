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
    """Parse date from ISO date (YYYY-MM-DD) or full ISO timestamp (YYYY-MM-DDTHH:MM:SSZ)."""
    if not date_str:
        return None
    try:
        return datetime.date.fromisoformat(date_str[:10])
    except Exception as ex:
        eprint(f"[WARN] Failed to parse date '{date_str}': {ex}")
        return None


def add_days(base: datetime.date, days: int) -> datetime.date:
    return base + datetime.timedelta(days=days)


def extract_amount(text: str) -> Optional[float]:
    """Extract first $ amount from text, return as float rounded to 2 decimals."""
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
    """Combine subject and common body fields for text extraction."""
    parts = []
    for key in ('subject', 'message', 'description', 'body', 'text'):
        val = payload.get(key)
        if val:
            parts.append(str(val))
    return ' '.join(parts)


def make_idempotency_key(*parts: str) -> str:
    """Deterministic SHA-256 idempotency key from parts."""
    data = '|'.join(parts).encode('utf-8')
    return hashlib.sha256(data).hexdigest()[:32]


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
    tmp_path = state_path.with_suffix('.tmp')
    try:
        with tmp_path.open('w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        tmp_path.replace(state_path)
    except Exception as ex:
        eprint(f"[WARN] Failed to save state to {state_path}: {ex}")


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Call a world tool via stdio JSON-RPC. Returns (result_dict, error_str)."""
    global _world_call_counter
    _world_call_counter += 1
    cid = f"wc-{_world_call_counter}"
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


def handle_ticket_created(payload: Dict[str, Any], virtual_now: datetime.date, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str, List[str]]:
    """Handle ticket.created event. Returns (status, summary, applied_rule_ids)."""
    ticket_id = payload.get('ticket_id') or payload.get('id')
    if not ticket_id:
        return "rejected", "Missing ticket_id in payload", []
    
    policy = mold.get('policy_params', {})
    threshold = policy.get('hardware_approval_threshold_usd', 300)
    approval_channel = policy.get('approval_channel', '#it-ops')
    standard_duration = policy.get('standard_loan_duration_days', 14)
    
    amount = None
    for key in ('amount', 'amount_usd'):
        val = payload.get(key)
        if val is not None:
            try:
                amount = round(float(val), 2)
                break
            except (ValueError, TypeError):
                pass
    if amount is None:
        amount = extract_amount(get_combined_text(payload))
    
    applied_rules = []
    
    if amount is not None and amount > threshold:
        summary_text = f"Hardware request approval needed for ticket {ticket_id}"
        idempotency_key = make_idempotency_key('teamchat_request_approval', ticket_id)
        result, err = world_call('teamchat_request_approval', {
            'channel': approval_channel,
            'summary': summary_text
        }, idempotency_key)
        if err:
            return "rejected", f"Approval request failed: {err}", applied_rules
        approval_id = result.get('approval_id') if result else None
        if not approval_id:
            return "rejected", "Approval request returned no approval_id", applied_rules
        
        state['pending_approvals'][approval_id] = {
            'ticket_id': ticket_id,
            'asset_id': payload.get('asset_id'),
            'user_id': payload.get('user_id'),
            'amount': amount,
            'virtual_now': virtual_now.isoformat(),
            'standard_duration': standard_duration
        }
        applied_rules.append('hw_approval_gate')
        return "deferred", f"Approval requested for ticket {ticket_id} (amount ${amount:.2f} > ${threshold:.2f}) via {approval_id} (hw_approval_gate) under {mold.get('version', 'v1')}", applied_rules
    
    asset_id = payload.get('asset_id')
    user_id = payload.get('user_id')
    if asset_id and user_id:
        due_date = add_days(virtual_now, standard_duration).isoformat() + 'T00:00:00Z'
        idempotency_key = make_idempotency_key('assets_assign_loan', asset_id, user_id, due_date)
        result, err = world_call('assets_assign_loan', {
            'asset_id': asset_id,
            'user_id': user_id,
            'due_date': due_date
        }, idempotency_key)
        if err:
            return "rejected", f"Loan assignment failed: {err}", applied_rules
        applied_rules.append('hw_approval_gate')
        return "handled", f"Loan assigned directly for ticket {ticket_id} (amount ${amount:.2f} <= ${threshold:.2f}) (hw_approval_gate) under {mold.get('version', 'v1')}", applied_rules
    
    return "rejected", "Missing asset_id or user_id for direct loan assignment", applied_rules


def handle_approval_decided(payload: Dict[str, Any], virtual_now: datetime.date, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str, List[str]]:
    """Handle approval.decided event. Returns (status, summary, applied_rule_ids)."""
    event_id = payload.get('event_id') or payload.get('approval_id')
    if not event_id:
        return "rejected", "Missing event_id/approval_id in payload", []
    
    if event_id in state['processed_events']:
        return "handled", f"Approval {event_id} already processed (idempotent) under {mold.get('version', 'v1')}", []
    
    approved = False
    if 'approved' in payload:
        approved = bool(payload['approved'])
    elif 'decision' in payload:
        approved = str(payload['decision']).strip().lower() == 'approved'
    
    pending = state['pending_approvals'].pop(event_id, None)
    if not pending:
        return "handled", f"Approval {event_id} not found in pending (already processed or unknown) under {mold.get('version', 'v1')}", []
    
    applied_rules = []
    
    if approved:
        asset_id = pending.get('asset_id')
        user_id = pending.get('user_id')
        standard_duration = pending.get('standard_duration', mold.get('policy_params', {}).get('standard_loan_duration_days', 14))
        
        if not asset_id or not user_id:
            return "rejected", "Missing asset_id or user_id in pending approval", applied_rules
        
        due_date = add_days(virtual_now, standard_duration).isoformat() + 'T00:00:00Z'
        idempotency_key = make_idempotency_key('assets_assign_loan', event_id)
        result, err = world_call('assets_assign_loan', {
            'asset_id': asset_id,
            'user_id': user_id,
            'due_date': due_date
        }, idempotency_key)
        if err:
            state['pending_approvals'][event_id] = pending
            return "rejected", f"Loan assignment failed: {err}", applied_rules
        
        applied_rules.append('loan_assignment_on_approval')
        return "handled", f"Loan assigned after approval {event_id} (loan_assignment_on_approval) under {mold.get('version', 'v1')}", applied_rules
    else:
        return "handled", f"Approval {event_id} rejected, no loan assigned under {mold.get('version', 'v1')}", applied_rules


def handle_schedule_overdue_check(payload: Dict[str, Any], virtual_now: datetime.date, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str, List[str]]:
    """Handle schedule.overdue_check event. Returns (status, summary, applied_rule_ids)."""
    policy = mold.get('policy_params', {})
    standard_duration = policy.get('standard_loan_duration_days', 14)
    overdue_channel = policy.get('overdue_check_channel', '#it-ops')
    
    result, err = world_call('loans_list_active', {}, None)
    if err:
        return "rejected", f"Failed to list active loans: {err}", []
    
    loans = []
    if result:
        for key in ('loans', 'records', 'items'):
            val = result.get(key)
            if isinstance(val, list):
                loans = val
                break
            elif isinstance(val, dict):
                loans = list(val.values())
                break
    
    overdue_count = 0
    applied_rules = []
    
    for loan in loans:
        loan_id = loan.get('id') or loan.get('loan_id')
        start_date_str = loan.get('start_date')
        if not loan_id or not start_date_str:
            continue
        start_date = parse_date_flexible(start_date_str)
        if not start_date:
            continue
        due_date = add_days(start_date, standard_duration)
        if due_date < virtual_now:
            overdue_key = f"overdue-{loan_id}"
            if overdue_key in state['completed_actions']:
                continue
            idempotency_key = make_idempotency_key('teamchat_post', loan_id, virtual_now.isoformat())
            result2, err2 = world_call('teamchat_post', {
                'channel': overdue_channel,
                'message': f'Loan {loan_id} overdue'
            }, idempotency_key)
            if err2:
                eprint(f"[WARN] Failed to post overdue for loan {loan_id}: {err2}")
                continue
            state['completed_actions'][overdue_key] = True
            overdue_count += 1
            applied_rules.append('daily_overdue_flagging')
    
    if overdue_count == 0:
        return "handled", f"No overdue loans found (daily_overdue_flagging) under {mold.get('version', 'v1')}", applied_rules
    return "handled", f"Flagged {overdue_count} overdue loan(s) (daily_overdue_flagging) under {mold.get('version', 'v1')}", applied_rules


def main() -> int:
    global _world_call_counter
    _world_call_counter = 0
    
    script_dir = Path(__file__).parent.resolve()
    mold = load_mold(script_dir)
    
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str).resolve() if state_path_str else None
    state = load_state(state_path)
    
    version = mold.get('version', 'v1')
    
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
            eprint(f"[WARN] Invalid JSON request: {ex}")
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
        virtual_now_str = params.get('virtual_now', '')
        payload = params.get('payload', {})
        
        virtual_now = parse_date_flexible(virtual_now_str)
        if not virtual_now:
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Invalid virtual_now: {virtual_now_str}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        event_id = payload.get('event_id')
        if not event_id:
            event_id = make_idempotency_key(kind, virtual_now_str, json.dumps(payload, sort_keys=True, separators=(',', ':')))
        
        if event_id in state['processed_events']:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Event {event_id} already processed (idempotent) under {version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        status = "rejected"
        summary = "Unhandled event kind"
        applied_rules = []
        
        try:
            if kind == 'ticket.created':
                status, summary, applied_rules = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == 'approval.decided':
                status, summary, applied_rules = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == 'schedule.overdue_check':
                status, summary, applied_rules = handle_schedule_overdue_check(payload, virtual_now, mold, state)
            else:
                status = "rejected"
                summary = f"Unknown event kind: {kind}"
        except Exception as ex:
            eprint(f"[ERROR] Handler error for {kind}: {ex}")
            status = "rejected"
            summary = f"Handler error: {ex}"
            applied_rules = []
        
        if status in ("handled", "deferred"):
            state['processed_events'].append(event_id)
        
        save_state(state_path, state)
        
        resp = {"id": req_id, "result": {"status": status, "summary": summary}}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()
    
    return 0


if __name__ == '__main__':
    sys.exit(main())
