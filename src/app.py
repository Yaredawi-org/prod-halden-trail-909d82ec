import json
import os
import sys
import re
import hashlib
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def log_debug(msg: str) -> None:
    sys.stderr.write(f"[DEBUG] {msg}\n")
    sys.stderr.flush()


def log_error(msg: str) -> None:
    sys.stderr.write(f"[ERROR] {msg}\n")
    sys.stderr.flush()


def parse_date(date_str: str) -> Optional[datetime.date]:
    """Parse date from YYYY-MM-DD or ISO-8601 UTC timestamp."""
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
    """Extract first $ amount from text, return as float."""
    if not text:
        return None
    match = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if match:
        try:
            return float(match.group(1).replace(',', ''))
        except ValueError:
            return None
    return None


def make_idempotency_key(*parts: str) -> str:
    """Create deterministic SHA-256 idempotency key from parts."""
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
        except Exception as e:
            log_error(f"Failed to load state from {state_path}: {e}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": []}


def save_state(state_path: Optional[Path], state: Dict[str, Any]) -> None:
    if not state_path:
        return
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=state_path.parent, delete=False, suffix='.tmp') as tf:
            json.dump(state, tf, separators=(',', ':'))
            tf.flush()
            os.fsync(tf.fileno())
            temp_name = tf.name
        os.replace(temp_name, state_path)
    except Exception as e:
        log_error(f"Failed to save state to {state_path}: {e}")


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Call a world tool via stdio JSON-RPC. Returns (result, error)."""
    cid = make_idempotency_key('call', tool_name, str(arguments))
    request = {
        "id": cid,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    sys.stdout.write(json.dumps(request, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world.call response"
    try:
        response = json.loads(line)
    except json.JSONDecodeError as e:
        return None, f"Invalid JSON from world.call: {e}"
    
    if response.get('id') != cid:
        return None, f"ID mismatch in world.call response: expected {cid}, got {response.get('id')}"
    
    if 'error' in response:
        return None, response['error']
    return response.get('result'), None


def handle_ticket_created(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], virtual_now: datetime) -> Tuple[str, str]:
    """Handle ticket.created event. Returns (status, summary)."""
    payload = params.get('payload', {})
    ticket_id = payload.get('ticket_id', '')
    subject = payload.get('subject', '')
    body = payload.get('message') or payload.get('description') or payload.get('body') or payload.get('text') or ''
    
    # Structured fields first
    amount = payload.get('amount') or payload.get('amount_usd')
    asset_id = payload.get('asset_id')
    user_id = payload.get('user_id')
    
    # Extract amount from text if not in structured fields
    if amount is None:
        combined_text = f"{subject} {body}"
        amount = extract_amount(combined_text)
    
    policy = mold.get('policy_params', {})
    threshold = policy.get('hardware_approval_threshold_usd', 300)
    approval_channel = policy.get('approval_channel', '#it-ops')
    
    # If we have structured asset_id and user_id but no amount, this is a non-threshold loan request
    if asset_id and user_id and amount is None:
        # This would be a direct loan request without approval needed
        # But per rules, we only have approval-gated loans, so reject
        return "rejected", f"Loan request missing amount for threshold check (ticket {ticket_id}) under {mold.get('version', 'v1')}"
    
    # Check threshold
    if amount is not None and amount > threshold:
        summary = f"Hardware request approval needed for ticket {ticket_id}"
        idempotency_key = make_idempotency_key('approval', ticket_id)
        result, error = world_call('teamchat_request_approval', {
            'channel': approval_channel,
            'summary': summary
        }, idempotency_key)
        
        if error:
            log_error(f"Approval request failed for ticket {ticket_id}: {error}")
            return "rejected", f"Failed to request approval for ticket {ticket_id}: {error} under {mold.get('version', 'v1')}"
        
        approval_id = result.get('approval_id') if result else None
        if not approval_id:
            return "rejected", f"Approval request returned no approval_id for ticket {ticket_id} under {mold.get('version', 'v1')}"
        
        # Store pending approval
        state['pending_approvals'][approval_id] = {
            'ticket_id': ticket_id,
            'asset_id': asset_id,
            'user_id': user_id,
            'amount': amount,
            'virtual_now': virtual_now.isoformat()
        }
        save_state(state_path, state)
        
        return "deferred", f"Approval requested for ticket {ticket_id} (amount ${amount:.2f} > ${threshold}) via approval {approval_id} (R1: hw_approval_gate) under {mold.get('version', 'v1')}"
    
    # Amount present but <= threshold - no approval needed per rules, but no direct loan tool either
    if amount is not None:
        return "handled", f"Ticket {ticket_id} amount ${amount:.2f} <= ${threshold}, no approval required (R1: hw_approval_gate) under {mold.get('version', 'v1')}"
    
    # No amount found at all
    return "rejected", f"Ticket {ticket_id} has no parseable amount for hardware approval check (R1: hw_approval_gate) under {mold.get('version', 'v1')}"


def handle_approval_decided(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], virtual_now: datetime) -> Tuple[str, str]:
    """Handle approval.decided event. Returns (status, summary)."""
    payload = params.get('payload', {})
    approval_id = payload.get('approval_id')
    approved = payload.get('approved')
    decision = payload.get('decision')
    
    # Accept boolean approved or string decision
    is_approved = False
    if isinstance(approved, bool):
        is_approved = approved
    elif isinstance(decision, str):
        is_approved = decision.lower() == 'approved'
    
    if not approval_id:
        return "rejected", f"Approval decision missing approval_id under {mold.get('version', 'v1')}"
    
    pending = state['pending_approvals'].get(approval_id)
    if not pending:
        return "handled", f"Approval {approval_id} not found in pending (already processed or unknown) under {mold.get('version', 'v1')}"
    
    # Deduplicate by event_id
    event_id = params.get('event_id') or payload.get('event_id')
    if event_id and event_id in state['processed_events']:
        return "handled", f"Approval decision event {event_id} already processed under {mold.get('version', 'v1')}"
    
    if is_approved:
        asset_id = pending.get('asset_id')
        user_id = pending.get('user_id')
        
        if not asset_id or not user_id:
            # Clean up pending
            del state['pending_approvals'][approval_id]
            save_state(state_path, state)
            return "rejected", f"Approved approval {approval_id} missing asset_id or user_id under {mold.get('version', 'v1')}"
        
        policy = mold.get('policy_params', {})
        loan_duration = policy.get('standard_loan_duration_days', 14)
        due_date = (virtual_now + timedelta(days=loan_duration)).date().isoformat() + 'T00:00:00Z'
        
        idempotency_key = make_idempotency_key('loan', approval_id)
        result, error = world_call('assets_assign_loan', {
            'asset_id': asset_id,
            'user_id': user_id,
            'due_date': due_date
        }, idempotency_key)
        
        if error:
            log_error(f"Loan assignment failed for approval {approval_id}: {error}")
            return "rejected", f"Failed to assign loan for approval {approval_id}: {error} under {mold.get('version', 'v1')}"
        
        # Record completed action
        state['completed_actions'].append({
            'approval_id': approval_id,
            'asset_id': asset_id,
            'user_id': user_id,
            'due_date': due_date,
            'assigned_at': virtual_now.isoformat()
        })
        
        # Clean up pending
        del state['pending_approvals'][approval_id]
        save_state(state_path, state)
        
        return "handled", f"Loan assigned for approval {approval_id}: asset {asset_id} to user {user_id} due {due_date} (R2: loan_assignment_on_approval) under {mold.get('version', 'v1')}"
    else:
        # Rejected - clean up pending
        ticket_id = pending.get('ticket_id', 'unknown')
        del state['pending_approvals'][approval_id]
        save_state(state_path, state)
        return "handled", f"Approval {approval_id} for ticket {ticket_id} rejected, no loan assigned (R2: loan_assignment_on_approval) under {mold.get('version', 'v1')}"


def handle_schedule_overdue_check(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], virtual_now: datetime) -> Tuple[str, str]:
    """Handle schedule.overdue_check event. Returns (status, summary)."""
    policy = mold.get('policy_params', {})
    loan_duration = policy.get('standard_loan_duration_days', 14)
    overdue_channel = policy.get('overdue_check_channel', '#it-ops')
    
    result, error = world_call('loans_list_active', {}, None)
    if error:
        log_error(f"Failed to list active loans: {error}")
        return "rejected", f"Failed to list active loans: {error} under {mold.get('version', 'v1')}"
    
    loans = []
    if result:
        # Accept multiple response shapes
        loans = result.get('loans') or result.get('records') or result.get('items') or []
        if isinstance(loans, dict):
            loans = list(loans.values())
    
    overdue_count = 0
    for loan in loans:
        loan_id = loan.get('id')
        start_date_str = loan.get('start_date')
        if not loan_id or not start_date_str:
            continue
        
        start_date = parse_date(start_date_str)
        if not start_date:
            continue
        
        due_date = start_date + timedelta(days=loan_duration)
        virtual_date = virtual_now.date()
        
        if due_date < virtual_date:
            idempotency_key = make_idempotency_key('overdue', loan_id)
            _, error = world_call('teamchat_post', {
                'channel': overdue_channel,
                'message': f'Loan {loan_id} overdue'
            }, idempotency_key)
            
            if error:
                log_error(f"Failed to post overdue notice for loan {loan_id}: {error}")
            else:
                overdue_count += 1
    
    return "handled", f"Overdue check completed: {overdue_count} overdue loans flagged (R3: daily_overdue_flagging) under {mold.get('version', 'v1')}"


def main() -> None:
    global state_path
    script_dir = Path(__file__).parent
    mold = load_mold(script_dir)
    
    # State persistence
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str) if state_path_str else None
    state = load_state(state_path)
    
    version = mold.get('version', 'v1')
    
    # Main loop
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
                "result": {"ok": True, "version": version}
            }
            sys.stdout.write(json.dumps(response, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            response = {
                "id": req_id,
                "error": f"Unknown method: {method}"
            }
            sys.stdout.write(json.dumps(response, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        # Deliver handling
        kind = params.get('kind', '')
        virtual_now_str = params.get('virtual_now', '')
        
        try:
            virtual_now = datetime.fromisoformat(virtual_now_str.replace('Z', '+00:00'))
        except Exception as e:
            log_error(f"Invalid virtual_now '{virtual_now_str}': {e}")
            response = {
                "id": req_id,
                "result": {"status": "rejected", "summary": f"Invalid virtual_now: {e} under {version}"}
            }
            sys.stdout.write(json.dumps(response, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        # Event deduplication
        event_id = params.get('event_id') or payload.get('event_id') if (payload := params.get('payload')) else None
        if not event_id:
            # Deterministic fallback
            event_id = make_idempotency_key('event', kind, virtual_now_str, str(params.get('payload', {})))
        
        if event_id in state['processed_events']:
            response = {
                "id": req_id,
                "result": {"status": "handled", "summary": f"Event {event_id} already processed under {version}"}
            }
            sys.stdout.write(json.dumps(response, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        status = "rejected"
        summary = f"Unhandled event kind: {kind} under {version}"
        
        try:
            if kind == 'ticket.created':
                status, summary = handle_ticket_created(params, mold, state, virtual_now)
            elif kind == 'approval.decided':
                status, summary = handle_approval_decided(params, mold, state, virtual_now)
            elif kind == 'schedule.overdue_check':
                status, summary = handle_schedule_overdue_check(params, mold, state, virtual_now)
            else:
                status = "rejected"
                summary = f"Unknown event kind: {kind} under {version}"
        except Exception as e:
            log_error(f"Error handling {kind}: {e}")
            status = "rejected"
            summary = f"Internal error handling {kind}: {e} under {version}"
        
        # Mark processed only after successful handling
        if status in ("handled", "deferred"):
            state['processed_events'].append(event_id)
            # Keep processed_events bounded
            if len(state['processed_events']) > 10000:
                state['processed_events'] = state['processed_events'][-5000:]
            save_state(state_path, state)
        
        response = {
            "id": req_id,
            "result": {"status": status, "summary": summary}
        }
        sys.stdout.write(json.dumps(response, separators=(',', ':')) + '\n')
        sys.stdout.flush()


if __name__ == '__main__':
    state_path = None  # Will be set in main()
    main()
