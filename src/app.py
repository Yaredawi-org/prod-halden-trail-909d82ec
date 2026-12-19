import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path

def log_debug(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)

def parse_date(s: str) -> datetime.date | None:
    if not s:
        return None
    s = s.strip()
    try:
        if 'T' in s:
            dt = datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.date()
        return datetime.date.fromisoformat(s)
    except Exception as e:
        log_debug(f"date parse error: {e} for '{s}'")
        return None

def extract_amount(text: str) -> float | None:
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except ValueError:
            return None
    return None

def make_idempotency_key(tool_name: str, *parts: str) -> str:
    data = tool_name + '|' + '|'.join(parts)
    return hashlib.sha256(data.encode()).hexdigest()[:32]

def load_mold() -> dict:
    script_dir = Path(__file__).parent
    mold_path = script_dir / 'mold.json'
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)

def load_state(state_path: str | None) -> dict:
    if state_path and os.path.exists(state_path):
        try:
            with open(state_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            log_debug(f"state load error: {e}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": [], "monotonic_counter": 0}

def save_state(state: dict, state_path: str | None) -> None:
    if not state_path:
        return
    tmp = state_path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        os.replace(tmp, state_path)
    except Exception as e:
        log_debug(f"state save error: {e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass

def world_call(tool_name: str, arguments: dict, idempotency_key: str | None) -> dict | None:
    cid = make_idempotency_key('call', tool_name, str(arguments))
    req = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    print(json.dumps(req, separators=(',', ':')), flush=True)
    line = sys.stdin.readline()
    if not line:
        return None
    try:
        resp = json.loads(line)
    except json.JSONDecodeError:
        return None
    if 'error' in resp:
        log_debug(f"world.call error {tool_name}: {resp['error']}")
        return None
    return resp.get('result')

def send_reply(ticket_id: str, message: str, signature: str) -> None:
    full = f"{message}\n\n---\n{signature}"
    key = make_idempotency_key('helpdesk_reply', ticket_id, full[:50])
    world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': full}, key)

def send_note(ticket_id: str, note: str) -> None:
    key = make_idempotency_key('helpdesk_note', ticket_id, note[:50])
    world_call('helpdesk_note', {'ticket_id': ticket_id, 'note': note}, key)

def set_status(ticket_id: str, status: str) -> None:
    key = make_idempotency_key('helpdesk_set_status', ticket_id, status)
    world_call('helpdesk_set_status', {'ticket_id': ticket_id, 'status': status}, key)

def request_approval(channel: str, ticket_id: str, amount: float, summary: str) -> str | None:
    key = make_idempotency_key('teamchat_request_approval', channel, ticket_id, str(amount))
    res = world_call('teamchat_request_approval', {'channel': channel, 'ticket_id': ticket_id, 'amount': amount, 'summary': summary}, key)
    if res and isinstance(res, dict):
        return res.get('approval_id')
    return None

def post_alert(channel: str, message: str) -> None:
    key = make_idempotency_key('teamchat_post', channel, message[:50])
    world_call('teamchat_post', {'channel': channel, 'message': message}, key)

def list_active_loans() -> list[dict]:
    res = world_call('loans_list_active', {}, None)
    if not res or not isinstance(res, dict):
        return []
    for key in ('loans', 'records', 'items'):
        val = res.get(key)
        if isinstance(val, list):
            return val
        if isinstance(val, dict):
            return list(val.values())
    return []

def assign_loan(ticket_id: str, asset_id: str, user_id: str, checkout_date: str, due_date: str) -> None:
    key = make_idempotency_key('assets_assign_loan', ticket_id, asset_id, user_id, checkout_date, due_date)
    world_call('assets_assign_loan', {'ticket_id': ticket_id, 'asset_id': asset_id, 'user_id': user_id, 'checkout_date': checkout_date, 'due_date': due_date}, key)

def handle_ticket_created(payload: dict, virtual_now: str, mold: dict, state: dict) -> tuple[str, str]:
    ticket_id = payload.get('ticket_id') or payload.get('id') or ''
    subject = payload.get('subject') or ''
    body = payload.get('message') or payload.get('description') or payload.get('body') or payload.get('text') or ''
    combined = f"{subject} {body}".strip()
    amount = None
    for field in ('amount', 'amount_usd'):
        val = payload.get(field)
        if val is not None:
            try:
                amount = float(val)
                break
            except (ValueError, TypeError):
                pass
    if amount is None:
        amount = extract_amount(combined)
    approval_limit = mold.get('policy_params', {}).get('approval_limit_usd', 300.0)
    approval_channel = mold.get('policy_params', {}).get('approval_channel', '#it-ops')
    signature = mold.get('policy_params', {}).get('reply_signature', 'IT Ops Support')
    window_days = mold.get('policy_params', {}).get('window_days', 14)
    
    # Structured non-threshold: equipment loan request
    is_loan = any(kw in combined.lower() for kw in ('loan', 'borrow', 'checkout', 'equipment loan'))
    if is_loan and amount is None:
        asset_id = payload.get('asset_id')
        user_id = payload.get('user_id') or payload.get('requester_id')
        if asset_id and user_id:
            checkout = parse_date(virtual_now)
            if checkout:
                due = checkout + datetime.timedelta(days=window_days)
                assign_loan(ticket_id, asset_id, user_id, checkout.isoformat(), due.isoformat())
                send_reply(ticket_id, f"Equipment loan assigned: asset {asset_id} to {user_id}. Due {due.isoformat()}.", signature)
                set_status(ticket_id, 'solved')
                return 'handled', f'Equipment loan assigned (R2) under {mold.get("version", "v1")}'
        send_reply(ticket_id, 'Loan request received but missing asset_id or user_id. Please provide both.', signature)
        return 'handled', f'Loan request missing fields (R2) under {mold.get("version", "v1")}'
    
    # Hardware purchase threshold
    if amount is not None and amount > approval_limit:
        summary = f'Hardware purchase request ${amount:.2f} (ticket {ticket_id})'
        approval_id = request_approval(approval_channel, ticket_id, amount, summary)
        if approval_id:
            state['pending_approvals'][approval_id] = {
                'ticket_id': ticket_id,
                'amount': amount,
                'action': 'provision_hardware',
                'summary': summary
            }
            send_reply(ticket_id, f'Your hardware purchase request (${amount:.2f}) requires approval. Awaiting decision.', signature)
            set_status(ticket_id, 'waiting_on_customer')
            return 'deferred', f'Approval requested for ${amount:.2f} (R1) under {mold.get("version", "v1")}'
        else:
            send_reply(ticket_id, 'Failed to request approval. Please contact IT Ops.', signature)
            return 'rejected', f'Approval request failed (R1) under {mold.get("version", "v1")}'
    
    # At or below limit, or no amount detected
    if amount is not None and amount <= approval_limit:
        send_reply(ticket_id, f'Hardware purchase request (${amount:.2f}) is within auto-approval limit. Proceeding.', signature)
        set_status(ticket_id, 'solved')
        return 'handled', f'Auto-approved ${amount:.2f} (R1) under {mold.get("version", "v1")}'
    
    # No amount, not a loan
    send_reply(ticket_id, 'Please specify the purchase amount for hardware requests.', signature)
    return 'handled', f'Amount requested (R1) under {mold.get("version", "v1")}'

def handle_approval_decided(payload: dict, virtual_now: str, mold: dict, state: dict) -> tuple[str, str]:
    approval_id = payload.get('approval_id')
    approved = payload.get('approved')
    decision = payload.get('decision')
    if approval_id is None:
        return 'handled', f'Missing approval_id (R1) under {mold.get("version", "v1")}'
    if isinstance(approved, bool):
        is_approved = approved
    elif isinstance(decision, str):
        is_approved = decision.strip().lower() == 'approved'
    else:
        is_approved = False
    
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return 'handled', f'Unknown approval_id {approval_id} (R1) under {mold.get("version", "v1")}'
    
    ticket_id = pending.get('ticket_id')
    amount = pending.get('amount')
    signature = mold.get('policy_params', {}).get('reply_signature', 'IT Ops Support')
    
    if is_approved:
        send_reply(ticket_id, f'Your hardware purchase request (${amount:.2f}) has been approved. Provisioning.', signature)
        set_status(ticket_id, 'solved')
        return 'handled', f'Approved ${amount:.2f} executed (R1) under {mold.get("version", "v1")}'
    else:
        send_reply(ticket_id, f'Your hardware purchase request (${amount:.2f}) was not approved.', signature)
        set_status(ticket_id, 'solved')
        return 'handled', f'Rejected ${amount:.2f} (R1) under {mold.get("version", "v1")}'

def handle_overdue_check(payload: dict, virtual_now: str, mold: dict, state: dict) -> tuple[str, str]:
    vdate = parse_date(virtual_now)
    if not vdate:
        return 'handled', f'Invalid virtual_now (R2) under {mold.get("version", "v1")}'
    loans = list_active_loans()
    window_days = mold.get('policy_params', {}).get('window_days', 14)
    approval_channel = mold.get('policy_params', {}).get('approval_channel', '#it-ops')
    flagged = 0
    for loan in loans:
        due_str = loan.get('due_date') or loan.get('dueDate')
        checkout_str = loan.get('checkout_date') or loan.get('assigned_at') or loan.get('start_date')
        asset_id = loan.get('asset_id') or loan.get('assetId')
        user_id = loan.get('user_id') or loan.get('userId')
        loan_id = loan.get('id') or loan.get('loan_id')
        overdue = False
        if due_str:
            due = parse_date(due_str)
            if due and vdate > due:
                overdue = True
        elif checkout_str:
            checkout = parse_date(checkout_str)
            if checkout and (vdate - checkout).days > window_days:
                overdue = True
        if overdue:
            msg = f'OVERDUE: Loan {loan_id or "?"} asset {asset_id or "?"} user {user_id or "?"} due {due_str or checkout_str}'
            post_alert(approval_channel, msg)
            flagged += 1
    return 'handled', f'Overdue check flagged {flagged} loans (R2) under {mold.get("version", "v1")}'

def main() -> None:
    mold = load_mold()
    version = mold.get('version', 'v1')
    state_path = os.environ.get('RUNTIME_STATE_PATH')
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
        except json.JSONDecodeError:
            continue
        
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params', {})
        
        if method == 'health':
            resp = {"id": req_id, "result": {"ok": True, "version": version}}
            print(json.dumps(resp, separators=(',', ':')), flush=True)
            continue
        
        if method != 'deliver':
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method}"}}
            print(json.dumps(resp, separators=(',', ':')), flush=True)
            continue
        
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload', {})
        event_id = payload.get('event_id')
        if not event_id:
            state['monotonic_counter'] += 1
            event_id = f"evt-{state['monotonic_counter']}-{hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:8]}"
        
        if event_id in state['processed_events']:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} under {version}"}}
            print(json.dumps(resp, separators=(',', ':')), flush=True)
            continue
        
        try:
            if kind == 'ticket.created':
                status, summary = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == 'approval.decided':
                status, summary = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == 'schedule.overdue_check':
                status, summary = handle_overdue_check(payload, virtual_now, mold, state)
            else:
                status, summary = 'rejected', f'Unknown kind {kind} under {version}'
        except Exception as e:
            log_debug(f"handler error: {e}")
            status, summary = 'rejected', f'Handler error: {e} under {version}'
        
        state['processed_events'].append(event_id)
        save_state(state, state_path)
        
        resp = {"id": req_id, "result": {"status": status, "summary": summary}}
        print(json.dumps(resp, separators=(',', ':')), flush=True)

if __name__ == '__main__':
    main()
