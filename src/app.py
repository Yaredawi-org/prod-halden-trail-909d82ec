import json
import os
import sys
import re
import hashlib
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def log_debug(msg: str) -> None:
    sys.stderr.write(f"[DEBUG] {msg}\n")
    sys.stderr.flush()


def log_error(msg: str) -> None:
    sys.stderr.write(f"[ERROR] {msg}\n")
    sys.stderr.flush()


def parse_date(date_str: str) -> Optional[datetime.date]:
    """Parse ISO date or datetime string to date object."""
    if not date_str:
        return None
    try:
        if 'T' in date_str:
            dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
            return dt.date()
        else:
            return datetime.strptime(date_str, '%Y-%m-%d').date()
    except Exception as e:
        log_error(f"Failed to parse date '{date_str}': {e}")
        return None


def extract_amount(text: str) -> Optional[float]:
    """Extract first $ amount from text."""
    if not text:
        return None
    match = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if match:
        try:
            return float(match.group(1).replace(',', ''))
        except ValueError:
            pass
    return None


def get_text_fields(payload: Dict[str, Any]) -> str:
    """Combine common text fields from payload."""
    fields = []
    for key in ('subject', 'message', 'description', 'body', 'text'):
        val = payload.get(key)
        if val:
            fields.append(str(val))
    return ' '.join(fields)


def is_hardware_request(payload: Dict[str, Any]) -> bool:
    """Check if payload indicates a hardware/equipment loan request."""
    text = get_text_fields(payload).lower()
    hardware_keywords = ['hardware', 'equipment', 'laptop', 'monitor', 'device', 'asset', 'loan', 'borrow']
    return any(kw in text for kw in hardware_keywords)


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Generate deterministic idempotency key including tool name."""
    content = tool_name + '|' + '|'.join(parts)
    return hashlib.sha256(content.encode()).hexdigest()[:32]


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict], Optional[str]]:
    """Call a world tool via JSON-RPC and return (result, error)."""
    cid = make_idempotency_key('call', tool_name, json.dumps(arguments, sort_keys=True))
    request = {
        "id": cid,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    sys.stdout.write(json.dumps(request) + '\n')
    sys.stdout.flush()
    
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world response"
    try:
        response = json.loads(line.strip())
    except json.JSONDecodeError as e:
        return None, f"Invalid JSON from world: {e}"
    
    if 'error' in response:
        return None, response['error']
    return response.get('result'), None


def load_mold() -> Dict[str, Any]:
    """Load mold.json from script directory."""
    script_dir = Path(__file__).parent
    mold_path = script_dir / 'mold.json'
    with open(mold_path, 'r') as f:
        return json.load(f)


def load_state(state_path: Optional[str]) -> Dict[str, Any]:
    """Load runtime state from file or return empty."""
    if not state_path:
        return {"processed_events": [], "pending_approvals": {}, "completed_actions": []}
    path = Path(state_path)
    if path.exists():
        try:
            with open(path, 'r') as f:
                return json.load(f)
        except Exception as e:
            log_error(f"Failed to load state from {state_path}: {e}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": []}


def save_state(state: Dict[str, Any], state_path: Optional[str]) -> None:
    """Save runtime state atomically."""
    if not state_path:
        return
    path = Path(state_path)
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False, suffix='.tmp') as tf:
            json.dump(state, tf)
            tf.flush()
            os.fsync(tf.fileno())
            temp_name = tf.name
        os.replace(temp_name, path)
    except Exception as e:
        log_error(f"Failed to save state to {state_path}: {e}")


def handle_ticket_created(payload: Dict[str, Any], virtual_now: str, mold: Dict, state: Dict) -> Tuple[str, str]:
    """Handle ticket.created event per hw_request_approval_required rule."""
    ticket_id = payload.get('ticket_id') or payload.get('id')
    if not ticket_id:
        return "rejected", "Missing ticket_id"
    
    amount_usd = payload.get('amount_usd')
    if amount_usd is None:
        text = get_text_fields(payload)
        amount_usd = extract_amount(text)
    
    threshold = mold['policy_params']['hardware_approval_threshold_usd']
    approval_channel = mold['policy_params']['approval_channel']
    loan_duration = mold['policy_params']['standard_loan_duration_days']
    
    if amount_usd is not None and amount_usd > threshold:
        summary = f"Hardware loan request {ticket_id}: ${amount_usd:.2f} exceeds ${threshold} threshold"
        idem_key = make_idempotency_key('teamchat_request_approval', ticket_id, str(amount_usd))
        result, error = world_call('teamchat_request_approval', {
            'channel': approval_channel,
            'summary': summary
        }, idem_key)
        
        if error:
            log_error(f"Approval request failed: {error}")
            return "rejected", f"Approval request failed: {error}"
        
        approval_id = result.get('approval_id') if result else None
        if not approval_id:
            return "rejected", "Approval tool did not return approval_id"
        
        start_date = parse_date(virtual_now)
        if not start_date:
            return "rejected", "Invalid virtual_now date"
        due_date = (start_date + timedelta(days=loan_duration)).isoformat() + 'T00:00:00Z'
        
        state['pending_approvals'][approval_id] = {
            'type': 'hardware_loan',
            'ticket_id': ticket_id,
            'asset_id': payload.get('asset_id'),
            'user_id': payload.get('user_id'),
            'amount_usd': amount_usd,
            'due_date': due_date,
            'start_date': start_date.isoformat()
        }
        save_state(state, os.environ.get('RUNTIME_STATE_PATH'))
        return "deferred", f"Approval requested for {ticket_id} (${amount_usd:.2f}) via {approval_id} (R1) under {mold['version']}"
    else:
        asset_id = payload.get('asset_id')
        user_id = payload.get('user_id')
        if not asset_id or not user_id:
            return "rejected", "Missing asset_id or user_id for direct assignment"
        
        start_date = parse_date(virtual_now)
        if not start_date:
            return "rejected", "Invalid virtual_now date"
        due_date = (start_date + timedelta(days=loan_duration)).isoformat() + 'T00:00:00Z'
        
        idem_key = make_idempotency_key('assets_assign_loan', asset_id, user_id, due_date)
        result, error = world_call('assets_assign_loan', {
            'asset_id': asset_id,
            'user_id': user_id,
            'due_date': due_date
        }, idem_key)
        
        if error:
            log_error(f"Loan assignment failed: {error}")
            return "rejected", f"Loan assignment failed: {error}"
        
        return "handled", f"Loan assigned directly for {ticket_id} (asset={asset_id}, user={user_id}, due={due_date}) (R1) under {mold['version']}"


def handle_approval_decided(payload: Dict[str, Any], virtual_now: str, mold: Dict, state: Dict) -> Tuple[str, str]:
    """Handle approval.decided event per loan_assignment_after_approval rule."""
    approval_id = payload.get('approval_id')
    if not approval_id:
        return "rejected", "Missing approval_id"
    
    approved = payload.get('approved')
    if approved is None:
        decision = payload.get('decision', '').lower()
        approved = decision == 'approved'
    
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return "handled", f"No pending action for approval {approval_id} (R2) under {mold['version']}"
    
    save_state(state, os.environ.get('RUNTIME_STATE_PATH'))
    
    if not approved:
        ticket_id = pending.get('ticket_id', 'unknown')
        return "handled", f"Approval {approval_id} rejected for {ticket_id} (R2) under {mold['version']}"
    
    if pending.get('type') != 'hardware_loan':
        return "handled", f"Unknown pending type for {approval_id} (R2) under {mold['version']}"
    
    asset_id = pending.get('asset_id')
    user_id = pending.get('user_id')
    due_date = pending.get('due_date')
    
    if not asset_id or not user_id or not due_date:
        return "rejected", "Missing asset_id, user_id, or due_date in pending approval"
    
    idem_key = make_idempotency_key('assets_assign_loan', asset_id, user_id, due_date)
    result, error = world_call('assets_assign_loan', {
        'asset_id': asset_id,
        'user_id': user_id,
        'due_date': due_date
    }, idem_key)
    
    if error:
        log_error(f"Loan assignment after approval failed: {error}")
        return "rejected", f"Loan assignment failed: {error}"
    
    ticket_id = pending.get('ticket_id', 'unknown')
    return "handled", f"Loan assigned after approval for {ticket_id} (asset={asset_id}, user={user_id}) (R2) under {mold['version']}"


def handle_overdue_check(payload: Dict[str, Any], virtual_now: str, mold: Dict, state: Dict) -> Tuple[str, str]:
    """Handle schedule.overdue_check event per daily_overdue_check rule."""
    virtual_date = parse_date(virtual_now)
    if not virtual_date:
        return "rejected", "Invalid virtual_now date"
    
    result, error = world_call('loans_list_active', {}, None)
    if error:
        log_error(f"Failed to list active loans: {error}")
        return "rejected", f"Failed to list loans: {error}"
    
    loans = []
    if result:
        loans = result.get('loans') or result.get('records') or result.get('items') or []
    
    overdue_count = 0
    channel = mold['policy_params']['overdue_notification_channel']
    
    for loan in loans:
        due_str = loan.get('due_date') or loan.get('dueDate')
        if not due_str:
            continue
        due_date = parse_date(due_str)
        if not due_date:
            continue
        if due_date < virtual_date:
            loan_id = loan.get('id') or loan.get('loan_id')
            asset_id = loan.get('asset_id')
            user_id = loan.get('user_id')
            msg = f"Overdue loan {loan_id}: asset={asset_id}, user={user_id}, due={due_str}"
            idem_key = make_idempotency_key('teamchat_post', channel, loan_id, due_str)
            _, error = world_call('teamchat_post', {
                'channel': channel,
                'message': msg
            }, idem_key)
            if error:
                log_error(f"Overdue notification failed for {loan_id}: {error}")
            else:
                overdue_count += 1
    
    return "handled", f"Overdue check completed: {overdue_count} overdue loans notified (R3) under {mold['version']}"


def main() -> None:
    mold = load_mold()
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    state = load_state(state_path)
    
    log_debug(f"Starting {mold['product_id']} v{mold['version']}, state_path={state_path}")
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as e:
            log_error(f"Invalid JSON request: {e}")
            continue
        
        req_id = request.get('id')
        method = request.get('method')
        params = request.get('params', {})
        
        if method == 'health':
            response = {
                "id": req_id,
                "result": {"ok": True, "version": mold['version']}
            }
            sys.stdout.write(json.dumps(response) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            response = {
                "id": req_id,
                "error": f"Unknown method: {method}"
            }
            sys.stdout.write(json.dumps(response) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload', {})
        
        event_id = payload.get('event_id')
        if not event_id:
            event_id = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]
        
        if event_id in state['processed_events']:
            response = {
                "id": req_id,
                "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored (R4) under {mold['version']}"}
            }
            sys.stdout.write(json.dumps(response) + '\n')
            sys.stdout.flush()
            continue
        
        try:
            if kind == 'ticket.created':
                status, summary = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == 'approval.decided':
                status, summary = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == 'schedule.overdue_check':
                status, summary = handle_overdue_check(payload, virtual_now, mold, state)
            else:
                status, summary = "rejected", f"Unknown event kind: {kind}"
        except Exception as e:
            log_error(f"Handler error for {kind}: {e}")
            status, summary = "rejected", f"Handler error: {e}"
        
        if status in ("handled", "deferred"):
            state['processed_events'].append(event_id)
            if len(state['processed_events']) > 10000:
                state['processed_events'] = state['processed_events'][-5000:]
            save_state(state, state_path)
        
        response = {
            "id": req_id,
            "result": {"status": status, "summary": summary}
        }
        sys.stdout.write(json.dumps(response) + '\n')
        sys.stdout.flush()


if __name__ == '__main__':
    main()
