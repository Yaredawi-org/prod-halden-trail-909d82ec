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


def parse_date(date_str: str) -> Optional[datetime.date]:
    """Parse date from YYYY-MM-DD or ISO timestamp, return date component."""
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
    """Combine common body aliases with subject for text analysis."""
    parts = []
    for key in ('message', 'description', 'body', 'text', 'subject'):
        val = payload.get(key)
        if val:
            parts.append(str(val))
    return ' '.join(parts)


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Deterministic SHA-256 idempotency key including tool name."""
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
    tmp_path = state_path.with_suffix('.tmp')
    try:
        with tmp_path.open('w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        tmp_path.replace(state_path)
    except Exception as ex:
        eprint(f"[ERROR] Failed to save state to {state_path}: {ex}")


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Call a world tool via stdio JSON-RPC. Returns (result_dict, error_str)."""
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


def handle_overdue_check(mold: Dict[str, Any], state: Dict[str, Any], virtual_now: str, req_id: str) -> Dict[str, Any]:
    policy = mold.get('policy_params', {})
    loan_period = policy.get('equipment_loan_period_days', 14)
    channel = policy.get('overdue_check_channel', '#it-ops')
    vnow_date = parse_date(virtual_now)
    if not vnow_date:
        return {"status": "rejected", "summary": f"Invalid virtual_now date: {virtual_now} (RULE_OVERDUE_CHECK_DAILY) under {mold.get('version', 'v1')}"}
    
    result, err = world_call('loans_list_active', {}, None)
    if err:
        return {"status": "rejected", "summary": f"Failed to list active loans: {err} (RULE_OVERDUE_CHECK_DAILY) under {mold.get('version', 'v1')}"}
    
    loans = []
    if isinstance(result, dict):
        for key in ('loans', 'records', 'items', 'data'):
            if key in result and isinstance(result[key], list):
                loans = result[key]
                break
        if not loans and result:
            loans = list(result.values()) if isinstance(list(result.values())[0], dict) else []
    elif isinstance(result, list):
        loans = result
    
    overdue = []
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        start_str = loan.get('loan_start_date') or loan.get('start_date') or loan.get('created_at')
        start_date = parse_date(start_str) if start_str else None
        if not start_date:
            continue
        delta = (vnow_date - start_date).days
        if delta > loan_period:
            overdue.append({
                'loan_id': loan.get('loan_id') or loan.get('id'),
                'asset_id': loan.get('asset_id'),
                'user_id': loan.get('user_id'),
                'days_overdue': delta - loan_period,
                'loan_start_date': str(start_date)
            })
    
    if overdue:
        lines = [f"Overdue equipment loans detected as of {vnow_date} (loan period: {loan_period} days):"]
        for o in overdue:
            lines.append(f"  - Loan {o['loan_id']}: Asset {o['asset_id']}, User {o['user_id']}, {o['days_overdue']} days overdue (started {o['loan_start_date']})")
        message = '\n'.join(lines)
        idem_key = make_idempotency_key('teamchat_post', 'overdue_check', virtual_now)
        _, err = world_call('teamchat_post', {'channel': channel, 'message': message}, idem_key)
        if err:
            return {"status": "rejected", "summary": f"Failed to post overdue alert: {err} (RULE_OVERDUE_CHECK_DAILY) under {mold.get('version', 'v1')}"}
        summary = f"Posted overdue alert for {len(overdue)} loans to {channel} (RULE_OVERDUE_CHECK_DAILY) under {mold.get('version', 'v1')}"
    else:
        message = f"No overdue equipment loans as of {vnow_date} (loan period: {loan_period} days)."
        idem_key = make_idempotency_key('teamchat_post', 'overdue_check', virtual_now)
        _, err = world_call('teamchat_post', {'channel': channel, 'message': message}, idem_key)
        if err:
            return {"status": "rejected", "summary": f"Failed to post overdue status: {err} (RULE_OVERDUE_CHECK_DAILY) under {mold.get('version', 'v1')}"}
        summary = f"Posted no-overdue status to {channel} (RULE_OVERDUE_CHECK_DAILY) under {mold.get('version', 'v1')}"
    
    return {"status": "handled", "summary": summary}


def handle_hardware_request(mold: Dict[str, Any], state: Dict[str, Any], payload: Dict[str, Any], virtual_now: str, req_id: str) -> Dict[str, Any]:
    policy = mold.get('policy_params', {})
    threshold = policy.get('hardware_request_approval_threshold_usd', 300)
    channel = policy.get('hardware_request_approval_channel', '#it-ops')
    
    amount = None
    for key in ('amount', 'amount_usd', 'cost', 'price'):
        val = payload.get(key)
        if val is not None:
            try:
                amount = round(float(val), 2)
                break
            except (ValueError, TypeError):
                pass
    
    if amount is None:
        body_text = get_body_text(payload)
        amount = extract_amount(body_text)
    
    if amount is None:
        ticket_id = payload.get('ticket_id') or payload.get('id') or 'unknown'
        idem_key = make_idempotency_key('helpdesk_reply', ticket_id, 'ask_amount')
        _, err = world_call('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f"Please provide the estimated cost for this hardware request to proceed with approval (threshold: ${threshold})."
        }, idem_key)
        if err:
            return {"status": "rejected", "summary": f"Failed to ask for amount: {err} (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version', 'v1')}"}
        return {"status": "deferred", "summary": f"Asked for hardware request amount on ticket {ticket_id} (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version', 'v1')}"}
    
    if amount <= threshold:
        ticket_id = payload.get('ticket_id') or payload.get('id') or 'unknown'
        idem_key = make_idempotency_key('helpdesk_note', ticket_id, 'below_threshold')
        _, err = world_call('helpdesk_note', {
            'ticket_id': ticket_id,
            'note': f"Hardware request amount ${amount:.2f} is within approval threshold (${threshold}). No approval required."
        }, idem_key)
        if err:
            return {"status": "rejected", "summary": f"Failed to add note: {err} (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version', 'v1')}"}
        return {"status": "handled", "summary": f"Hardware request ${amount:.2f} below threshold ${threshold}, noted (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version', 'v1')}"}
    
    ticket_id = payload.get('ticket_id') or payload.get('id')
    user_id = payload.get('user_id') or payload.get('requester_id')
    asset_type = payload.get('asset_type') or payload.get('hardware_type')
    
    if not ticket_id or not user_id:
        return {"status": "rejected", "summary": f"Missing ticket_id or user_id for hardware request approval (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version', 'v1')}"}
    
    approval_msg = f"Hardware request approval required: Ticket {ticket_id}, User {user_id}, Amount ${amount:.2f} (threshold: ${threshold})"
    if asset_type:
        approval_msg += f", Type: {asset_type}"
    
    idem_key = make_idempotency_key('teamchat_request_approval', ticket_id, str(amount), user_id)
    result, err = world_call('teamchat_request_approval', {
        'channel': channel,
        'message': approval_msg,
        'requester_id': user_id,
        'amount_usd': amount
    }, idem_key)
    
    if err:
        return {"status": "rejected", "summary": f"Failed to request approval: {err} (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version', 'v1')}"}
    
    approval_id = None
    if isinstance(result, dict):
        approval_id = result.get('approval_id') or result.get('id')
    
    if not approval_id:
        return {"status": "rejected", "summary": f"Approval request returned no approval_id (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version', 'v1')}"}
    
    state['pending_approvals'][approval_id] = {
        'action': 'assets_assign_loan',
        'ticket_id': ticket_id,
        'user_id': user_id,
        'asset_type': asset_type,
        'amount': amount,
        'virtual_now': virtual_now
    }
    
    return {"status": "deferred", "summary": f"Approval requested for hardware request ${amount:.2f} (approval_id: {approval_id}) (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version', 'v1')}"}


def handle_approval_decision(mold: Dict[str, Any], state: Dict[str, Any], payload: Dict[str, Any], virtual_now: str, req_id: str) -> Dict[str, Any]:
    approval_id = payload.get('approval_id') or payload.get('id')
    if not approval_id:
        return {"status": "rejected", "summary": "Missing approval_id in approval decision event"}
    
    approved = False
    if 'approved' in payload:
        approved = bool(payload['approved'])
    elif 'decision' in payload:
        approved = str(payload['decision']).lower() == 'approved'
    
    event_id = payload.get('event_id')
    if event_id and event_id in state.get('processed_events', []):
        return {"status": "handled", "summary": f"Duplicate approval decision event {event_id} ignored"}
    
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"No pending action for approval_id {approval_id} (already processed or expired)"}
    
    if not approved:
        ticket_id = pending.get('ticket_id')
        if ticket_id:
            idem_key = make_idempotency_key('helpdesk_reply', ticket_id, 'rejected')
            _, err = world_call('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f"Hardware request approval was denied."
            }, idem_key)
            if err:
                eprint(f"[WARN] Failed to notify rejection: {err}")
        return {"status": "handled", "summary": f"Approval {approval_id} denied, hardware request rejected"}
    
    action = pending.get('action')
    if action == 'assets_assign_loan':
        ticket_id = pending.get('ticket_id')
        user_id = pending.get('user_id')
        asset_type = pending.get('asset_type')
        amount = pending.get('amount')
        
        if not ticket_id or not user_id:
            return {"status": "rejected", "summary": f"Missing ticket_id or user_id in pending approval {approval_id}"}
        
        assign_args = {'user_id': user_id}
        if asset_type:
            assign_args['asset_type'] = asset_type
        
        idem_key = make_idempotency_key('assets_assign_loan', ticket_id, user_id, asset_type or '')
        result, err = world_call('assets_assign_loan', assign_args, idem_key)
        
        if err:
            state['pending_approvals'][approval_id] = pending
            return {"status": "rejected", "summary": f"Failed to assign loan: {err} (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version', 'v1')}"}
        
        loan_id = None
        if isinstance(result, dict):
            loan_id = result.get('loan_id') or result.get('id')
        
        idem_key2 = make_idempotency_key('helpdesk_reply', ticket_id, 'approved')
        msg = f"Hardware request approved and loan assigned."
        if loan_id:
            msg += f" Loan ID: {loan_id}"
        _, err2 = world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': msg}, idem_key2)
        if err2:
            eprint(f"[WARN] Failed to notify approval: {err2}")
        
        return {"status": "handled", "summary": f"Approval {approval_id} granted, loan assigned (loan_id: {loan_id}) (RULE_HARDWARE_REQUEST_APPROVAL) under {mold.get('version', 'v1')}"}
    
    return {"status": "rejected", "summary": f"Unknown pending action '{action}' for approval {approval_id}"}


def is_hardware_request(payload: Dict[str, Any]) -> bool:
    """Check if payload indicates a hardware request."""
    text = get_body_text(payload).lower()
    hw_keywords = ['hardware', 'laptop', 'monitor', 'dock', 'keyboard', 'mouse', 'headset', 'webcam', 'equipment', 'device', 'computer', 'macbook', 'thinkpad', 'desktop', 'workstation']
    return any(kw in text for kw in hw_keywords)


def main() -> int:
    script_dir = Path(__file__).parent.resolve()
    mold = load_mold(script_dir)
    
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str).resolve() if state_path_str else None
    
    state = load_state(state_path)
    
    version = mold.get('version', 'v1')
    event_kinds = mold.get('event_kinds', [])
    
    eprint(f"[INFO] Halden Trail v{version} started, state_path={state_path}")
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as ex:
            eprint(f"[ERROR] Invalid JSON request: {ex}")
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
            event_id = f"evt-{kind}-{hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]}"
        
        if event_id in state.get('processed_events', []):
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored under {version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        try:
            if kind == 'schedule.overdue_check':
                result = handle_overdue_check(mold, state, virtual_now, req_id)
            elif kind in ('ticket.created', 'ticket.updated', 'request.created', 'request.submitted'):
                if is_hardware_request(payload):
                    result = handle_hardware_request(mold, state, payload, virtual_now, req_id)
                else:
                    result = {"status": "handled", "summary": f"Non-hardware ticket event {kind} acknowledged under {version}"}
            elif kind in ('approval.granted', 'approval.denied', 'approval.decided'):
                result = handle_approval_decision(mold, state, payload, virtual_now, req_id)
            else:
                result = {"status": "handled", "summary": f"Unhandled event kind '{kind}' acknowledged under {version}"}
        except Exception as ex:
            eprint(f"[ERROR] Exception handling {kind}: {ex}")
            result = {"status": "rejected", "summary": f"Internal error handling {kind}: {ex} under {version}"}
        
        if result.get('status') in ('handled', 'deferred'):
            state.setdefault('processed_events', []).append(event_id)
        
        save_state(state_path, state)
        
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()
    
    return 0


if __name__ == '__main__':
    sys.exit(main())
