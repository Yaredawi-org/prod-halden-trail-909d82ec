import json
import os
import sys
import hashlib
import re
from datetime import datetime, timedelta
from pathlib import Path

def log_debug(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)

def parse_date_flexible(date_str: str):
    """Parse YYYY-MM-DD or full ISO-8601 UTC timestamp to date object."""
    if not date_str:
        return None
    try:
        if 'T' in date_str:
            dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
            return dt.date()
        return datetime.strptime(date_str[:10], '%Y-%m-%d').date()
    except Exception as e:
        log_debug(f'date parse error: {e} for {date_str}')
        return None

def extract_amount(text: str):
    """Extract first $amount from text, return float or None."""
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except ValueError:
            return None
    return None

def make_idempotency_key(*parts) -> str:
    """Deterministic SHA-256 key from parts."""
    data = '|'.join(str(p) for p in parts)
    return hashlib.sha256(data.encode()).hexdigest()[:32]

class Runtime:
    def __init__(self, mold_path: Path, state_path: Path | None):
        self.mold_path = mold_path
        self.state_path = state_path
        self.mold = self._load_mold()
        self.state = self._load_state()
        self.monotonic = 0
    
    def _load_mold(self) -> dict:
        with open(self.mold_path, 'r') as f:
            return json.load(f)
    
    def _load_state(self) -> dict:
        if self.state_path and self.state_path.exists():
            try:
                with open(self.state_path, 'r') as f:
                    return json.load(f)
            except Exception as e:
                log_debug(f'state load error: {e}')
        return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}
    
    def _save_state(self) -> None:
        if not self.state_path:
            return
        tmp = self.state_path.with_suffix('.tmp')
        try:
            with open(tmp, 'w') as f:
                json.dump(self.state, f)
            tmp.replace(self.state_path)
        except Exception as e:
            log_debug(f'state save error: {e}')
    
    def _next_monotonic(self) -> int:
        self.monotonic += 1
        return self.monotonic
    
    def _event_id(self, payload: dict) -> str:
        eid = payload.get('event_id')
        if eid:
            return str(eid)
        return make_idempotency_key('event', self._next_monotonic())
    
    def _is_processed(self, event_id: str) -> bool:
        return event_id in self.state.get('processed_events', [])
    
    def _mark_processed(self, event_id: str) -> None:
        if 'processed_events' not in self.state:
            self.state['processed_events'] = []
        if event_id not in self.state['processed_events']:
            self.state['processed_events'].append(event_id)
    
    def call_world(self, tool_name: str, arguments: dict, idempotency_key: str | None) -> dict | None:
        req = {
            "id": make_idempotency_key('call', tool_name, self._next_monotonic()),
            "method": "world.call",
            "params": {"tool_name": tool_name, "arguments": arguments}
        }
        if idempotency_key is not None:
            req["params"]["idempotency_key"] = idempotency_key
        print(json.dumps(req), flush=True)
        line = sys.stdin.readline()
        if not line:
            return None
        try:
            resp = json.loads(line)
        except json.JSONDecodeError:
            log_debug(f'world.call response parse error: {line}')
            return None
        if 'error' in resp:
            log_debug(f'world.call error: {resp["error"]}')
            return None
        return resp.get('result')
    
    def handle_deliver(self, req_id: str, params: dict) -> dict:
        kind = params.get('kind', '')
        virtual_now_str = params.get('virtual_now', '')
        payload = params.get('payload', {})
        
        virtual_now = parse_date_flexible(virtual_now_str)
        if virtual_now is None:
            try:
                virtual_now = datetime.fromisoformat(virtual_now_str.replace('Z', '+00:00')).date()
            except Exception:
                virtual_now = datetime.utcnow().date()
        
        event_id = self._event_id(payload)
        if self._is_processed(event_id):
            return {"status": "handled", "summary": f'Duplicate event {event_id} ignored (v1)'}
        
        version = self.mold.get('version', 'v1')
        policy = self.mold.get('policy_params', {})
        loan_window = policy.get('loan_window_days', 14)
        approval_channel = policy.get('approval_channel', '#it-ops')
        
        if kind == 'schedule.overdue_check':
            result = self.call_world('loans_list_active', {}, None)
            if result is None:
                return {"status": "rejected", "summary": f'loans_list_active failed (v1)'}
            
            loans = []
            if isinstance(result, dict):
                for key in ('loans', 'records', 'items'):
                    if key in result and isinstance(result[key], list):
                        loans = result[key]
                        break
                if not loans and result:
                    loans = list(result.values())
            elif isinstance(result, list):
                loans = result
            
            posted_ids = []
            for loan in loans:
                if not isinstance(loan, dict):
                    continue
                loan_id = loan.get('loan_id') or loan.get('id')
                start_date_str = loan.get('start_date') or loan.get('loan_start_date')
                if not loan_id or not start_date_str:
                    continue
                start_date = parse_date_flexible(start_date_str)
                if start_date is None:
                    continue
                due_date = start_date + timedelta(days=loan_window)
                if virtual_now > due_date:
                    days_overdue = (virtual_now - due_date).days
                    msg = f'Loan {loan_id} is {days_overdue} day(s) overdue (due {due_date}, window {loan_window} days)'
                    ikey = make_idempotency_key('teamchat_post', 'overdue', loan_id, virtual_now_str)
                    post_res = self.call_world('teamchat_post', {
                        'channel': approval_channel,
                        'message': msg
                    }, ikey)
                    if post_res is not None:
                        posted_ids.append(loan_id)
            
            self._mark_processed(event_id)
            self._save_state()
            summary = f'Overdue check completed for {len(posted_ids)} loan(s) (v1)'
            if posted_ids:
                summary += f' [loans: {', '.join(posted_ids)}]'
            return {"status": "handled", "summary": summary}
        
        self._mark_processed(event_id)
        self._save_state()
        return {"status": "handled", "summary": f'Unhandled kind {kind} (v1)'}

def main():
    script_dir = Path(__file__).parent
    mold_path = script_dir / 'mold.json'
    state_path = None
    env_path = os.environ.get('RUNTIME_STATE_PATH')
    if env_path:
        state_path = Path(env_path)
    
    runtime = Runtime(mold_path, state_path)
    
    for line in sys.stdin:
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
            resp = {
                "id": req_id,
                "result": {"ok": True, "version": runtime.mold.get('version', 'v1')}
            }
            print(json.dumps(resp), flush=True)
        elif method == 'deliver':
            try:
                result = runtime.handle_deliver(req_id, params)
            except Exception as e:
                log_debug(f'handle_deliver error: {e}')
                result = {"status": "rejected", "summary": f'Internal error (v1)'}
            resp = {"id": req_id, "result": result}
            print(json.dumps(resp), flush=True)
        else:
            resp = {"id": req_id, "error": f'Unknown method {method}'}
            print(json.dumps(resp), flush=True)

if __name__ == '__main__':
    main()
