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


def load_mold() -> Dict[str, Any]:
    script_dir = Path(__file__).parent
    mold_path = script_dir / 'mold.json'
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)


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
        eprint(f'date parse error: {s} -> {ex}')
        return None


def days_between(start: datetime.date, end: datetime.date) -> int:
    return (end - start).days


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
    return hashlib.sha256(data.encode('utf-8')).hexdigest()[:32]


class StateStore:
    def __init__(self, path: Optional[str]):
        self.path = path
        self.data = {
            'processed_events': [],
            'pending_approvals': {},
            'completed_actions': {},
            'event_counter': 0
        }
        if path and os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    loaded = json.load(f)
                    self.data.update(loaded)
            except Exception as ex:
                eprint(f'failed to load state from {path}: {ex}')

    def save(self):
        if not self.path:
            return
        tmp = self.path + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.data, f, separators=(',', ':'))
            os.replace(tmp, self.path)
        except Exception as ex:
            eprint(f'failed to save state to {self.path}: {ex}')
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

    def is_processed(self, event_id: str) -> bool:
        return event_id in self.data['processed_events']

    def mark_processed(self, event_id: str):
        if event_id not in self.data['processed_events']:
            self.data['processed_events'].append(event_id)

    def get_pending(self, approval_id: str) -> Optional[Dict[str, Any]]:
        return self.data['pending_approvals'].get(approval_id)

    def set_pending(self, approval_id: str, action: Dict[str, Any]):
        self.data['pending_approvals'][approval_id] = action

    def pop_pending(self, approval_id: str) -> Optional[Dict[str, Any]]:
        return self.data['pending_approvals'].pop(approval_id, None)

    def is_action_completed(self, action_key: str) -> bool:
        return action_key in self.data['completed_actions']

    def mark_action_completed(self, action_key: str):
        self.data['completed_actions'][action_key] = True

    def next_event_id(self) -> str:
        self.data['event_counter'] += 1
        return f'evt-{self.data["event_counter"]:06d}'


def call_world(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    cid = make_idempotency_key('call', tool_name, idempotency_key or 'none')
    req = {
        'id': cid,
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
        return None, 'no response from world'
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as ex:
        return None, f'invalid json from world: {ex}'
    if 'error' in resp:
        return None, resp['error']
    return resp.get('result'), None


def handle_ticket_created(payload: Dict[str, Any], virtual_now: datetime.date, mold: Dict[str, Any], state: StateStore) -> Tuple[str, str]:
    ticket_id = payload.get('ticket_id') or payload.get('id') or ''
    subject = payload.get('subject') or ''
    body = payload.get('message') or payload.get('description') or payload.get('body') or payload.get('text') or ''
    combined_text = (subject + ' ' + body).strip()
    combined_lower = combined_text.lower()

    loan_amount = None
    for key in ('loan_amount_usd', 'amount_usd', 'amount'):
        val = payload.get(key)
        if val is not None:
            try:
                loan_amount = float(val)
                break
            except (ValueError, TypeError):
                pass
    if loan_amount is None:
        loan_amount = extract_amount(combined_text)

    loan_duration = None
    for key in ('loan_duration_days', 'duration_days', 'days'):
        val = payload.get(key)
        if val is not None:
            try:
                loan_duration = int(val)
                break
            except (ValueError, TypeError):
                pass

    requester_id = payload.get('requester_id') or payload.get('user_id') or payload.get('requester') or ''
    asset_id = payload.get('asset_id') or payload.get('equipment_id') or ''
    asset_type = payload.get('asset_type') or payload.get('equipment_type') or ''

    policy = mold.get('policy_params', {})
    max_days = policy.get('standard_loan_max_days', 14)
    threshold = policy.get('hardware_approval_threshold_usd', 300)
    approval_channel = policy.get('approval_channel', '#it-ops')

    is_equipment_loan = any(kw in combined_lower for kw in ('equipment loan', 'equipment-loan', 'loan equipment', 'borrow equipment'))
    is_hardware_request = any(kw in combined_lower for kw in ('hardware request', 'hardware-request', 'request hardware', 'need hardware'))

    if is_equipment_loan:
        missing = []
        if loan_amount is None:
            missing.append('loan amount')
        if loan_duration is None:
            missing.append('loan duration')
        if not requester_id:
            missing.append('requester')
        if not asset_id:
            missing.append('asset id')
        if missing:
            msg = 'Loan amount ${:.2f} is within auto-approval threshold, but missing: {}. Please provide.'.format(loan_amount or 0.0, ', '.join(missing))
            call_world('helpdesk_reply', {'ticket_id': ticket_id, 'message': msg}, make_idempotency_key('helpdesk_reply', ticket_id, 'missing_fields'))
            return 'deferred', f'Awaiting loan amount for {ticket_id} under {mold.get("version", "v1")}'

        if loan_duration <= max_days and loan_amount <= threshold:
            idem = make_idempotency_key('assets_assign_loan', ticket_id, str(loan_amount), str(loan_duration))
            res, err = call_world('assets_assign_loan', {
                'ticket_id': ticket_id,
                'requester_id': requester_id,
                'asset_id': asset_id,
                'loan_start_date': virtual_now.isoformat(),
                'loan_duration_days': loan_duration
            }, idem)
            if err:
                call_world('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'Failed to assign loan: {err}'}, make_idempotency_key('helpdesk_reply', ticket_id, 'assign_failed'))
                return 'rejected', f'Asset assignment failed for {ticket_id} under {mold.get("version", "v1")}'
            call_world('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'resolved'}, make_idempotency_key('helpdesk_set_status', ticket_id, 'resolved'))
            call_world('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'Equipment loan approved and assigned for {loan_duration} days (${loan_amount:.2f}).'}, make_idempotency_key('helpdesk_reply', ticket_id, 'approved'))
            return 'handled', f'Auto-approved standard loan {ticket_id} (R1) under {mold.get("version", "v1")}'
        elif loan_amount > threshold:
            idem = make_idempotency_key('teamchat_request_approval', ticket_id, str(loan_amount))
            res, err = call_world('teamchat_request_approval', {
                'channel': approval_channel,
                'title': f'Hardware Request Approval: {ticket_id}',
                'details': f'Ticket: {ticket_id}\nRequester: {requester_id}\nAsset: {asset_id} ({asset_type})\nAmount: ${loan_amount:.2f}\nDuration: {loan_duration} days\nThreshold: ${threshold:.2f}',
                'approvers': ['it-ops-lead']
            }, idem)
            if err or not res or 'approval_id' not in res:
                call_world('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'Failed to request approval: {err or "no approval_id"}'}, make_idempotency_key('helpdesk_reply', ticket_id, 'approval_failed'))
                return 'rejected', f'Approval request failed for {ticket_id} under {mold.get("version", "v1")}'
            approval_id = res['approval_id']
            state.set_pending(approval_id, {
                'type': 'assign_loan',
                'ticket_id': ticket_id,
                'requester_id': requester_id,
                'asset_id': asset_id,
                'loan_start_date': virtual_now.isoformat(),
                'loan_duration_days': loan_duration,
                'loan_amount': loan_amount
            })
            call_world('helpdesk_note', {'ticket_id': ticket_id, 'message': f'Approval requested in {approval_channel} (approval_id: {approval_id}).'}, make_idempotency_key('helpdesk_note', ticket_id, 'approval_requested'))
            return 'deferred', f'Approval requested for {ticket_id} (R2) under {mold.get("version", "v1")}'
        else:
            call_world('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'Loan duration {loan_duration} days exceeds maximum {max_days} days for auto-approval.'}, make_idempotency_key('helpdesk_reply', ticket_id, 'duration_exceeded'))
            return 'rejected', f'Duration exceeded for {ticket_id} under {mold.get("version", "v1")}'

    elif is_hardware_request:
        if loan_amount is None:
            call_world('helpdesk_reply', {'ticket_id': ticket_id, 'message': 'Hardware request requires a loan amount (USD). Please provide.'}, make_idempotency_key('helpdesk_reply', ticket_id, 'missing_amount'))
            return 'deferred', f'Awaiting loan amount for {ticket_id} under {mold.get("version", "v1")}'
        if loan_amount > threshold:
            idem = make_idempotency_key('teamchat_request_approval', ticket_id, str(loan_amount))
            res, err = call_world('teamchat_request_approval', {
                'channel': approval_channel,
                'title': f'Hardware Request Approval: {ticket_id}',
                'details': f'Ticket: {ticket_id}\nRequester: {requester_id}\nAsset: {asset_id} ({asset_type})\nAmount: ${loan_amount:.2f}\nThreshold: ${threshold:.2f}',
                'approvers': ['it-ops-lead']
            }, idem)
            if err or not res or 'approval_id' not in res:
                call_world('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'Failed to request approval: {err or "no approval_id"}'}, make_idempotency_key('helpdesk_reply', ticket_id, 'approval_failed'))
                return 'rejected', f'Approval request failed for {ticket_id} under {mold.get("version", "v1")}'
            approval_id = res['approval_id']
            state.set_pending(approval_id, {
                'type': 'assign_loan',
                'ticket_id': ticket_id,
                'requester_id': requester_id,
                'asset_id': asset_id,
                'loan_start_date': virtual_now.isoformat(),
                'loan_duration_days': loan_duration or max_days,
                'loan_amount': loan_amount
            })
            call_world('helpdesk_note', {'ticket_id': ticket_id, 'message': f'Approval requested in {approval_channel} (approval_id: {approval_id}).'}, make_idempotency_key('helpdesk_note', ticket_id, 'approval_requested'))
            return 'deferred', f'Approval requested for {ticket_id} (R2) under {mold.get("version", "v1")}'
        else:
            call_world('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'Hardware request amount ${loan_amount:.2f} is within threshold. Please specify if this is an equipment loan with duration and asset details.'}, make_idempotency_key('helpdesk_reply', ticket_id, 'within_threshold'))
            return 'deferred', f'Awaiting loan details for {ticket_id} under {mold.get("version", "v1")}'

    else:
        call_world('helpdesk_reply', {'ticket_id': ticket_id, 'message': 'I can help with equipment loans or hardware requests. Please clarify your request.'}, make_idempotency_key('helpdesk_reply', ticket_id, 'clarify'))
        return 'deferred', f'Unrecognized request type for {ticket_id} under {mold.get("version", "v1")}'


def handle_approval_decided(payload: Dict[str, Any], virtual_now: datetime.date, mold: Dict[str, Any], state: StateStore) -> Tuple[str, str]:
    approval_id = payload.get('approval_id') or ''
    approved = False
    if 'approved' in payload:
        approved = bool(payload['approved'])
    elif 'decision' in payload:
        approved = str(payload['decision']).strip().lower() == 'approved'
    event_id = payload.get('event_id') or f'approval-{approval_id}-{str(approved).lower()}'

    if state.is_processed(event_id):
        return 'handled', f'Duplicate approval decision {event_id} under {mold.get("version", "v1")}'

    pending = state.pop_pending(approval_id)
    if not pending:
        return 'handled', f'No pending action for approval {approval_id} under {mold.get("version", "v1")}'

    action_key = f'{approval_id}-{pending["type"]}-{pending["ticket_id"]}'
    if state.is_action_completed(action_key):
        return 'handled', f'Action already completed for {action_key} under {mold.get("version", "v1")}'

    if approved:
        if pending['type'] == 'assign_loan':
            idem = make_idempotency_key('assets_assign_loan', pending['ticket_id'], str(pending['loan_amount']), str(pending['loan_duration_days']))
            res, err = call_world('assets_assign_loan', {
                'ticket_id': pending['ticket_id'],
                'requester_id': pending['requester_id'],
                'asset_id': pending['asset_id'],
                'loan_start_date': pending['loan_start_date'],
                'loan_duration_days': pending['loan_duration_days']
            }, idem)
            if err:
                call_world('helpdesk_reply', {'ticket_id': pending['ticket_id'], 'message': f'Failed to assign loan after approval: {err}'}, make_idempotency_key('helpdesk_reply', pending['ticket_id'], 'assign_failed_after_approval'))
                state.mark_processed(event_id)
                return 'rejected', f'Asset assignment failed after approval for {pending["ticket_id"]} under {mold.get("version", "v1")}'
            call_world('helpdesk_set_status', {'ticket_id': pending['ticket_id'], 'status': 'approved'}, make_idempotency_key('helpdesk_set_status', pending['ticket_id'], 'approved'))
            call_world('helpdesk_reply', {'ticket_id': pending['ticket_id'], 'message': f'Your hardware request has been approved and the loan assigned for {pending["loan_duration_days"]} days (${pending["loan_amount"]:.2f}).'}, make_idempotency_key('helpdesk_reply', pending['ticket_id'], 'approved_after_approval'))
            state.mark_action_completed(action_key)
            state.mark_processed(event_id)
            return 'handled', f'Approved loan assigned for {pending["ticket_id"]} (R2) under {mold.get("version", "v1")}'
    else:
        call_world('helpdesk_reply', {'ticket_id': pending['ticket_id'], 'message': 'Your hardware request was not approved.'}, make_idempotency_key('helpdesk_reply', pending['ticket_id'], 'rejected'))
        call_world('helpdesk_set_status', {'ticket_id': pending['ticket_id'], 'status': 'rejected'}, make_idempotency_key('helpdesk_set_status', pending['ticket_id'], 'rejected'))
        state.mark_action_completed(action_key)
        state.mark_processed(event_id)
        return 'handled', f'Approval rejected for {pending["ticket_id"]} (R2) under {mold.get("version", "v1")}'

    state.mark_processed(event_id)
    return 'handled', f'Approval decision processed for {approval_id} under {mold.get("version", "v1")}'


def handle_schedule_overdue_check(payload: Dict[str, Any], virtual_now: datetime.date, mold: Dict[str, Any], state: StateStore) -> Tuple[str, str]:
    policy = mold.get('policy_params', {})
    max_days = policy.get('standard_loan_max_days', 14)
    approval_channel = policy.get('approval_channel', '#it-ops')

    res, err = call_world('loans_list_active', {}, None)
    if err:
        return 'rejected', f'Failed to list active loans: {err} under {mold.get("version", "v1")}'

    loans = []
    if isinstance(res, dict):
        for key in ('loans', 'records', 'items', 'data'):
            if key in res and isinstance(res[key], list):
                loans = res[key]
                break
        if not loans:
            loans = list(res.values()) if all(isinstance(v, dict) for v in res.values()) else []
    elif isinstance(res, list):
        loans = res

    overdue = []
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        start_str = loan.get('loan_start_date') or loan.get('start_date') or ''
        start_date = parse_date(start_str)
        if not start_date:
            continue
        if days_between(start_date, virtual_now) > max_days:
            overdue.append({
                'loan_id': loan.get('loan_id') or loan.get('id') or 'unknown',
                'asset_id': loan.get('asset_id') or 'unknown',
                'requester_id': loan.get('requester_id') or loan.get('user_id') or 'unknown',
                'start_date': start_str,
                'days_overdue': days_between(start_date, virtual_now) - max_days
            })

    if overdue:
        lines = [f'Overdue Loans as of {virtual_now.isoformat()} (max {max_days} days):']
        for o in overdue:
            lines.append(f"  - Loan {o['loan_id']}: Asset {o['asset_id']}, Requester {o['requester_id']}, Started {o['start_date']}, {o['days_overdue']} days overdue")
        message = '\n'.join(lines)
        call_world('teamchat_post', {'channel': approval_channel, 'message': message}, make_idempotency_key('teamchat_post', 'overdue', virtual_now.isoformat()))
        return 'handled', f'Flagged {len(overdue)} overdue loans (R3) under {mold.get("version", "v1")}'
    else:
        call_world('teamchat_post', {'channel': approval_channel, 'message': f'No overdue loans as of {virtual_now.isoformat()} (max {max_days} days).'}, make_idempotency_key('teamchat_post', 'overdue_none', virtual_now.isoformat()))
        return 'handled', f'No overdue loans (R3) under {mold.get("version", "v1")}'


def main():
    mold = load_mold()
    version = mold.get('version', 'v1')
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    state = StateStore(state_path)

    sys.stdout.write(json.dumps({'id': 'init', 'result': {'ok': True, 'version': version}}, separators=(',', ':')) + '\n')
    sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as ex:
            eprint(f'invalid request json: {ex}')
            continue

        req_id = req.get('id', '')
        method = req.get('method', '')
        params = req.get('params', {}) or {}

        if method == 'health':
            sys.stdout.write(json.dumps({'id': req_id, 'result': {'ok': True, 'version': version}}, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue

        if method != 'deliver':
            sys.stdout.write(json.dumps({'id': req_id, 'result': {'status': 'rejected', 'summary': f'Unknown method {method} under {version}'}}, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue

        kind = params.get('kind', '')
        virtual_now_str = params.get('virtual_now', '')
        payload = params.get('payload', {}) or {}

        virtual_now = parse_date(virtual_now_str) or datetime.date.today()

        event_id = payload.get('event_id')
        if not event_id:
            event_id = state.next_event_id()

        if state.is_processed(event_id):
            sys.stdout.write(json.dumps({'id': req_id, 'result': {'status': 'handled', 'summary': f'Duplicate event {event_id} under {version}'}}, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue

        try:
            if kind == 'ticket.created':
                status, summary = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == 'approval.decided':
                status, summary = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == 'schedule.overdue_check':
                status, summary = handle_schedule_overdue_check(payload, virtual_now, mold, state)
            else:
                status, summary = 'rejected', f'Unsupported event kind {kind} under {version}'
        except Exception as ex:
            eprint(f'handler error: {ex}')
            status, summary = 'rejected', f'Handler error: {ex} under {version}'

        if status in ('handled', 'deferred'):
            state.mark_processed(event_id)
        state.save()

        sys.stdout.write(json.dumps({'id': req_id, 'result': {'status': status, 'summary': summary}}, separators=(',', ':')) + '\n')
        sys.stdout.flush()


if __name__ == '__main__':
    main()
