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


def parse_date(s: str) -> Optional[datetime.date]:
    if not s:
        return None
    s = s.strip()
    try:
        if 'T' in s:
            dt = datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.date()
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


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    data = tool_name + '|' + '|'.join(parts)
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
        except Exception as ex:
            eprint(f"[state-load-error] {ex}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def save_state(state: Dict[str, Any], state_path: Optional[str]) -> None:
    if not state_path:
        return
    tmp = state_path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        os.replace(tmp, state_path)
    except Exception as ex:
        eprint(f"[state-save-error] {ex}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def call_world(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    cid = make_idempotency_key('call', tool_name, json.dumps(arguments, sort_keys=True))
    req = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments}}
    if idempotency_key is not None:
        req["params"]["idempotency_key"] = idempotency_key
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world response"
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as ex:
        return None, f"invalid JSON from world: {ex}"
    if 'error' in resp:
        return None, resp['error']
    return resp.get('result'), None


def handle_overdue_check(virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[str]) -> Dict[str, Any]:
    policy = mold.get('policy_params', {})
    loan_duration = int(policy.get('loan_duration_days', 14))
    approval_channel = policy.get('approval_channel', '#it-ops')
    vdate = parse_date(virtual_now)
    if not vdate:
        return {"status": "rejected", "summary": f"Invalid virtual_now: {virtual_now}"}
    
    result, err = call_world('loans_list_active', {}, None)
    if err:
        return {"status": "rejected", "summary": f"loans_list_active failed: {err}"}
    
    loans = []
    if isinstance(result, dict):
        for key in ('loans', 'records', 'items', 'data'):
            if key in result and isinstance(result[key], list):
                loans = result[key]
                break
        if not loans and result:
            loans = list(result.values())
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
        start_date = parse_date(start_str)
        if not start_date:
            continue
        age = (vdate - start_date).days
        if age > loan_duration:
            msg = f"Overdue loan detected: {loan_id} (age {age} days, limit {loan_duration} days)"
            ikey = make_idempotency_key('teamchat_post', loan_id, virtual_now)
            _, err = call_world('teamchat_post', {"channel": approval_channel, "message": msg}, ikey)
            if err:
                eprint(f"[teamchat_post-error] {loan_id}: {err}")
            else:
                overdue_count += 1
    
    save_state(state, state_path)
    return {"status": "handled", "summary": f"Overdue check completed: {overdue_count} overdue loans posted to {approval_channel} (RULE-001) under {mold.get('version', 'v1')}"}


def handle_hardware_request(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[str]) -> Dict[str, Any]:
    policy = mold.get('policy_params', {})
    threshold = float(policy.get('hardware_approval_threshold_usd', 300))
    approval_channel = policy.get('approval_channel', '#it-ops')
    
    amount = None
    for field in ('amount', 'amount_usd', 'requested_amount', 'cost', 'price'):
        if field in payload and payload[field] is not None:
            try:
                amount = float(payload[field])
                break
            except (ValueError, TypeError):
                pass
    if amount is None:
        text_parts = []
        for field in ('subject', 'message', 'description', 'body', 'text'):
            val = payload.get(field)
            if val:
                text_parts.append(str(val))
        amount = extract_amount(' '.join(text_parts))
    
    if amount is None:
        return {"status": "rejected", "summary": "Hardware request missing amount; cannot evaluate approval threshold (RULE-002)"}
    
    if amount <= threshold:
        asset_id = payload.get('asset_id') or payload.get('hardware_id') or payload.get('item_id')
        user_id = payload.get('user_id') or payload.get('requester_id') or payload.get('employee_id')
        if not asset_id or not user_id:
            return {"status": "rejected", "summary": "Hardware request missing asset_id or user_id for assignment"}
        ikey = make_idempotency_key('assets_assign_loan', asset_id, user_id, virtual_now)
        _, err = call_world('assets_assign_loan', {"asset_id": asset_id, "user_id": user_id}, ikey)
        if err:
            return {"status": "rejected", "summary": f"assets_assign_loan failed: {err}"}
        save_state(state, state_path)
        return {"status": "handled", "summary": f"Hardware request ${amount:.2f} <= ${threshold:.2f}; assigned directly (RULE-002) under {mold.get('version', 'v1')}"}
    
    request_id = payload.get('request_id') or payload.get('ticket_id') or payload.get('id')
    if not request_id:
        request_id = make_idempotency_key('request', json.dumps(payload, sort_keys=True)[:100])
    
    msg = f"Hardware request {request_id} requires approval: amount ${amount:.2f} exceeds threshold ${threshold:.2f}"
    ikey = make_idempotency_key('teamchat_request_approval', request_id, virtual_now)
    result, err = call_world('teamchat_request_approval', {"channel": approval_channel, "message": msg, "amount_usd": amount}, ikey)
    if err:
        return {"status": "rejected", "summary": f"teamchat_request_approval failed: {err}"}
    
    approval_id = None
    if isinstance(result, dict):
        approval_id = result.get('approval_id') or result.get('id')
    if not approval_id:
        return {"status": "rejected", "summary": "Approval request did not return approval_id"}
    
    state['pending_approvals'][approval_id] = {
        "request_id": request_id,
        "amount": amount,
        "asset_id": payload.get('asset_id') or payload.get('hardware_id') or payload.get('item_id'),
        "user_id": payload.get('user_id') or payload.get('requester_id') or payload.get('employee_id'),
        "virtual_now": virtual_now,
        "executed": False
    }
    save_state(state, state_path)
    return {"status": "deferred", "summary": f"Hardware request {request_id} (${amount:.2f}) sent for approval (approval_id={approval_id}) (RULE-002) under {mold.get('version', 'v1')}"}


def handle_approval_decision(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[str]) -> Dict[str, Any]:
    approval_id = payload.get('approval_id') or payload.get('id')
    if not approval_id:
        return {"status": "rejected", "summary": "Approval decision missing approval_id"}
    
    approved = False
    if 'approved' in payload:
        approved = bool(payload['approved'])
    elif 'decision' in payload:
        approved = str(payload['decision']).strip().lower() == 'approved'
    
    pending = state['pending_approvals'].get(approval_id)
    if not pending:
        return {"status": "handled", "summary": f"Approval {approval_id} not found in pending; already processed or unknown"}
    
    if pending.get('executed'):
        return {"status": "handled", "summary": f"Approval {approval_id} already executed"}
    
    if approved:
        asset_id = pending.get('asset_id')
        user_id = pending.get('user_id')
        if asset_id and user_id:
            ikey = make_idempotency_key('assets_assign_loan', asset_id, user_id, virtual_now)
            _, err = call_world('assets_assign_loan', {"asset_id": asset_id, "user_id": user_id}, ikey)
            if err:
                return {"status": "rejected", "summary": f"assets_assign_loan failed after approval: {err}"}
        pending['executed'] = True
        save_state(state, state_path)
        return {"status": "handled", "summary": f"Approval {approval_id} approved; hardware assigned (RULE-002) under {mold.get('version', 'v1')}"}
    else:
        request_id = pending.get('request_id', 'unknown')
        msg = f"Hardware request {request_id} (approval {approval_id}) was rejected"
        ikey = make_idempotency_key('teamchat_post', approval_id, 'rejected')
        _, err = call_world('teamchat_post', {"channel": mold.get('policy_params', {}).get('approval_channel', '#it-ops'), "message": msg}, ikey)
        if err:
            eprint(f"[teamchat_post-error] rejection notice: {err}")
        pending['executed'] = True
        save_state(state, state_path)
        return {"status": "handled", "summary": f"Approval {approval_id} rejected; request {request_id} closed (RULE-002) under {mold.get('version', 'v1')}"}


def main() -> None:
    mold = read_mold()
    version = mold.get('version', 'v1')
    event_kinds = set(mold.get('event_kinds', []))
    
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    state = load_state(state_path)
    
    processed = set(state.get('processed_events', []))
    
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
            event_id = make_idempotency_key('event', kind, virtual_now, json.dumps(payload, sort_keys=True)[:200])
        
        if event_id in processed:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        try:
            if kind == 'schedule.overdue_check':
                result = handle_overdue_check(virtual_now, mold, state, state_path)
            elif kind in ('hardware.requested', 'hardware.request.created', 'ticket.created', 'request.created'):
                result = handle_hardware_request(payload, virtual_now, mold, state, state_path)
            elif kind in ('approval.decided', 'approval.decision', 'approval.response'):
                result = handle_approval_decision(payload, virtual_now, mold, state, state_path)
            else:
                result = {"status": "rejected", "summary": f"Unsupported event kind: {kind}"}
        except Exception as ex:
            eprint(f"[handler-error] {kind}: {ex}")
            result = {"status": "rejected", "summary": f"Handler error: {ex}"}
        
        if result.get('status') in ('handled', 'deferred'):
            processed.add(event_id)
            state['processed_events'] = list(processed)[-10000:]
        
        save_state(state, state_path)
        
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()


if __name__ == '__main__':
    main()
