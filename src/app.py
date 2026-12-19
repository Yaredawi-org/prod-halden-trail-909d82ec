import sys
import json
import os
import hashlib
import re
from datetime import datetime, date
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
        return datetime.strptime(s[:10], '%Y-%m-%d').date()
    except Exception as ex:
        eprint(f"[WARN] date parse failed for '{s}': {ex}")
        return None


def extract_amount(text: str) -> Optional[float]:
    """Extract first $amount from text, return float rounded to 2dp."""
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return round(float(m.group(1).replace(',', '')), 2)
        except ValueError:
            return None
    return None


def make_idempotency_key(*parts: str) -> str:
    """Deterministic SHA-256 hex of joined parts."""
    joined = '|'.join(str(p) for p in parts)
    return hashlib.sha256(joined.encode()).hexdigest()[:32]


class Runtime:
    def __init__(self, mold_path: Path, state_path: Optional[Path]):
        self.mold_path = mold_path
        self.state_path = state_path
        self.mold = self._load_mold()
        self.state = self._load_state()
        self.monotonic = 0

    def _load_mold(self) -> Dict[str, Any]:
        with self.mold_path.open('r', encoding='utf-8') as f:
            return json.load(f)

    def _load_state(self) -> Dict[str, Any]:
        if self.state_path and self.state_path.exists():
            try:
                with self.state_path.open('r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception as ex:
                eprint(f"[WARN] failed to load state: {ex}")
        return {
            "processed_events": [],
            "pending_approvals": {},
            "completed_actions": {}
        }

    def _save_state(self):
        if not self.state_path:
            return
        tmp = self.state_path.with_suffix('.tmp')
        try:
            with tmp.open('w', encoding='utf-8') as f:
                json.dump(self.state, f, separators=(',', ':'))
            tmp.replace(self.state_path)
        except Exception as ex:
            eprint(f"[WARN] failed to save state: {ex}")

    def _next_monotonic(self) -> int:
        self.monotonic += 1
        return self.monotonic

    def _event_id(self, payload: Dict[str, Any], kind: str, virtual_now: str) -> str:
        if payload.get('event_id'):
            return str(payload['event_id'])
        base = f"{kind}|{virtual_now}|{self._next_monotonic()}"
        return make_idempotency_key(base)

    def _is_processed(self, event_id: str) -> bool:
        return event_id in self.state.get('processed_events', [])

    def _mark_processed(self, event_id: str):
        lst = self.state.setdefault('processed_events', [])
        if event_id not in lst:
            lst.append(event_id)

    def _call_world(self, tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Call world tool, return (result_dict, error_str)."""
        cid = make_idempotency_key('call', tool_name, str(self._next_monotonic()))
        req = {
            "id": cid,
            "method": "world.call",
            "params": {
                "tool_name": tool_name,
                "arguments": arguments,
                "idempotency_key": idempotency_key
            }
        }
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

    def handle_health(self, req_id: str) -> Dict[str, Any]:
        return {
            "id": req_id,
            "result": {
                "ok": True,
                "version": self.mold.get('version', 'v1')
            }
        }

    def handle_deliver(self, req_id: str, params: Dict[str, Any]) -> Dict[str, Any]:
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload', {}) or {}
        version = self.mold.get('version', 'v1')
        policy = self.mold.get('policy_params', {})
        loan_duration = int(policy.get('loan_duration_days', 14))
        hw_threshold = float(policy.get('hardware_approval_threshold_usd', 300))
        approval_channel = policy.get('approval_channel', '#it-ops')

        event_id = self._event_id(payload, kind, virtual_now)
        if self._is_processed(event_id):
            return {
                "id": req_id,
                "result": {
                    "status": "handled",
                    "summary": f"Duplicate event {event_id} ignored (RULE-001) under {version}"
                }
            }

        try:
            if kind == 'schedule.overdue_check':
                return self._handle_overdue_check(req_id, event_id, virtual_now, loan_duration, approval_channel, version)
            elif kind in ('ticket.created', 'request.created', 'hardware.requested'):
                return self._handle_hardware_request(req_id, event_id, kind, payload, virtual_now, hw_threshold, approval_channel, version)
            elif kind in ('approval.decision', 'approval.decided'):
                return self._handle_approval_decision(req_id, event_id, payload, version)
            else:
                return {
                    "id": req_id,
                    "result": {
                        "status": "rejected",
                        "summary": f"Unknown event kind '{kind}' (RULE-001) under {version}"
                    }
                }
        except Exception as ex:
            eprint(f"[ERROR] deliver handler crashed: {ex}")
            return {
                "id": req_id,
                "result": {
                    "status": "rejected",
                    "summary": f"Internal error: {ex} (RULE-001) under {version}"
                }
            }
        finally:
            self._save_state()

    def _handle_overdue_check(self, req_id: str, event_id: str, virtual_now: str, loan_duration: int, approval_channel: str, version: str) -> Dict[str, Any]:
        vnow_date = parse_date_flexible(virtual_now)
        if not vnow_date:
            return {
                "id": req_id,
                "result": {
                    "status": "rejected",
                    "summary": f"Invalid virtual_now '{virtual_now}' (RULE-001) under {version}"
                }
            }

        result, err = self._call_world('loans_list_active', {}, None)
        if err:
            return {
                "id": req_id,
                "result": {
                    "status": "rejected",
                    "summary": f"loans_list_active failed: {err} (RULE-001) under {version}"
                }
            }

        loans = []
        if isinstance(result, dict):
            for key in ('loans', 'records', 'items', 'data'):
                val = result.get(key)
                if isinstance(val, list):
                    loans = val
                    break
                if isinstance(val, dict):
                    loans = list(val.values())
                    break
        elif isinstance(result, list):
            loans = result

        overdue = []
        for loan in loans:
            if not isinstance(loan, dict):
                continue
            loan_date_str = loan.get('loan_date') or loan.get('start_date') or loan.get('created_at')
            loan_date = parse_date_flexible(loan_date_str) if loan_date_str else None
            if not loan_date:
                continue
            age = (vnow_date - loan_date).days
            if age > loan_duration:
                overdue.append(loan)

        posted = 0
        for loan in overdue:
            loan_id = loan.get('loan_id') or loan.get('id') or loan.get('asset_id')
            user = loan.get('user_id') or loan.get('borrower_id') or loan.get('user')
            asset = loan.get('asset_id') or loan.get('asset') or loan.get('item')
            msg = f"OVERDUE LOAN: Loan {loan_id} (asset {asset}) borrowed by {user} is {age} days overdue (limit {loan_duration} days)."
            ikey = make_idempotency_key('teamchat_post', 'overdue', str(loan_id), virtual_now)
            _, err = self._call_world('teamchat_post', {"channel": approval_channel, "message": msg}, ikey)
            if not err:
                posted += 1
            else:
                eprint(f"[WARN] teamchat_post failed for loan {loan_id}: {err}")

        self._mark_processed(event_id)
        return {
            "id": req_id,
            "result": {
                "status": "handled",
                "summary": f"Overdue check completed: {posted} overdue loans posted to {approval_channel} (RULE-001) under {version}"
            }
        }

    def _handle_hardware_request(self, req_id: str, event_id: str, kind: str, payload: Dict[str, Any], virtual_now: str, hw_threshold: float, approval_channel: str, version: str) -> Dict[str, Any]:
        subject = str(payload.get('subject') or '')
        body = str(payload.get('message') or payload.get('description') or payload.get('body') or payload.get('text') or '')
        combined = f"{subject} {body}"

        amount = None
        for field in ('amount', 'amount_usd', 'cost', 'price', 'value'):
            val = payload.get(field)
            if val is not None:
                try:
                    amount = round(float(val), 2)
                    break
                except (ValueError, TypeError):
                    pass
        if amount is None:
            amount = extract_amount(combined)

        user_id = payload.get('user_id') or payload.get('requester_id') or payload.get('user') or payload.get('email')
        asset_id = payload.get('asset_id') or payload.get('item_id') or payload.get('hardware_id') or payload.get('equipment_id')
        request_id = payload.get('request_id') or payload.get('ticket_id') or payload.get('id')

        if amount is not None and amount > hw_threshold:
            if not user_id:
                self._mark_processed(event_id)
                return {
                    "id": req_id,
                    "result": {
                        "status": "rejected",
                        "summary": f"Hardware request missing user_id for approval (RULE-002) under {version}"
                    }
                }
            msg = f"Hardware request {request_id or event_id}: {subject} — ${amount:.2f} exceeds ${hw_threshold:.2f} threshold. Approval required in {approval_channel}."
            ikey = make_idempotency_key('teamchat_request_approval', 'hardware', str(request_id or event_id), str(amount), virtual_now)
            result, err = self._call_world('teamchat_request_approval', {
                "channel": approval_channel,
                "message": msg,
                "requester": str(user_id),
                "amount_usd": amount
            }, ikey)
            if err:
                self._mark_processed(event_id)
                return {
                    "id": req_id,
                    "result": {
                        "status": "rejected",
                        "summary": f"Approval request failed: {err} (RULE-002) under {version}"
                    }
                }
            approval_id = None
            if isinstance(result, dict):
                approval_id = result.get('approval_id') or result.get('id')
            if not approval_id:
                self._mark_processed(event_id)
                return {
                    "id": req_id,
                    "result": {
                        "status": "rejected",
                        "summary": f"Approval tool returned no approval_id (RULE-002) under {version}"
                    }
                }
            self.state.setdefault('pending_approvals', {})[approval_id] = {
                "event_id": event_id,
                "request_id": request_id,
                "user_id": user_id,
                "asset_id": asset_id,
                "amount": amount,
                "virtual_now": virtual_now,
                "kind": kind
            }
            self._mark_processed(event_id)
            return {
                "id": req_id,
                "result": {
                    "status": "deferred",
                    "summary": f"Hardware request ${amount:.2f} > ${hw_threshold:.2f}, approval {approval_id} requested in {approval_channel} (RULE-002) under {version}"
                }
            }
        else:
            if not user_id or not asset_id:
                self._mark_processed(event_id)
                return {
                    "id": req_id,
                    "result": {
                        "status": "rejected",
                        "summary": f"Hardware request missing user_id or asset_id for direct assignment (RULE-002) under {version}"
                    }
                }
            ikey = make_idempotency_key('assets_assign_loan', 'direct', str(request_id or event_id), str(user_id), str(asset_id), virtual_now)
            _, err = self._call_world('assets_assign_loan', {
                "user_id": str(user_id),
                "asset_id": str(asset_id),
                "loan_date": virtual_now[:10]
            }, ikey)
            if err:
                self._mark_processed(event_id)
                return {
                    "id": req_id,
                    "result": {
                        "status": "rejected",
                        "summary": f"Direct assignment failed: {err} (RULE-002) under {version}"
                    }
                }
            self.state.setdefault('completed_actions', {})[event_id] = {"action": "assets_assign_loan", "user_id": user_id, "asset_id": asset_id}
            self._mark_processed(event_id)
            return {
                "id": req_id,
                "result": {
                    "status": "handled",
                    "summary": f"Hardware request ${amount:.2f if amount else 'N/A'} <= ${hw_threshold:.2f}, directly assigned asset {asset_id} to user {user_id} (RULE-002) under {version}"
                }
            }

    def _handle_approval_decision(self, req_id: str, event_id: str, payload: Dict[str, Any], version: str) -> Dict[str, Any]:
        approval_id = payload.get('approval_id') or payload.get('id')
        approved = False
        if 'approved' in payload:
            approved = bool(payload['approved'])
        elif 'decision' in payload:
            approved = str(payload['decision']).strip().lower() == 'approved'

        if not approval_id:
            self._mark_processed(event_id)
            return {
                "id": req_id,
                "result": {
                    "status": "rejected",
                    "summary": f"Approval decision missing approval_id (RULE-002) under {version}"
                }
            }

        pending = self.state.get('pending_approvals', {}).pop(approval_id, None)
        if not pending:
            self._mark_processed(event_id)
            return {
                "id": req_id,
                "result": {
                    "status": "handled",
                    "summary": f"Approval {approval_id} not found or already processed (RULE-002) under {version}"
                }
            }

        dedup_key = f"{approval_id}:{approved}"
        if dedup_key in self.state.get('completed_actions', {}):
            self._mark_processed(event_id)
            return {
                "id": req_id,
                "result": {
                    "status": "handled",
                    "summary": f"Duplicate approval decision for {approval_id} ignored (RULE-002) under {version}"
                }
            }

        if approved:
            user_id = pending.get('user_id')
            asset_id = pending.get('asset_id')
            virtual_now = pending.get('virtual_now')
            request_id = pending.get('request_id')
            if user_id and asset_id:
                ikey = make_idempotency_key('assets_assign_loan', 'approved', str(request_id or approval_id), str(user_id), str(asset_id), virtual_now or '')
                _, err = self._call_world('assets_assign_loan', {
                    "user_id": str(user_id),
                    "asset_id": str(asset_id),
                    "loan_date": (virtual_now or '')[:10]
                }, ikey)
                if err:
                    self._mark_processed(event_id)
                    return {
                        "id": req_id,
                        "result": {
                            "status": "rejected",
                            "summary": f"Approved assignment failed: {err} (RULE-002) under {version}"
                        }
                    }
                self.state.setdefault('completed_actions', {})[dedup_key] = {"action": "assets_assign_loan", "user_id": user_id, "asset_id": asset_id}
                self._mark_processed(event_id)
                return {
                    "id": req_id,
                    "result": {
                        "status": "handled",
                        "summary": f"Approval {approval_id} granted, asset {asset_id} assigned to user {user_id} (RULE-002) under {version}"
                    }
                }
            else:
                self._mark_processed(event_id)
                return {
                    "id": req_id,
                    "result": {
                        "status": "rejected",
                        "summary": f"Approved but missing user_id/asset_id in pending record (RULE-002) under {version}"
                    }
                }
        else:
            self.state.setdefault('completed_actions', {})[dedup_key] = {"action": "rejected", "approval_id": approval_id}
            self._mark_processed(event_id)
            return {
                "id": req_id,
                "result": {
                    "status": "handled",
                    "summary": f"Approval {approval_id} denied, hardware request rejected (RULE-002) under {version}"
                }
            }

    def run(self):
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
            params = req.get('params', {}) or {}
            if method == 'health':
                resp = self.handle_health(req_id)
            elif method == 'deliver':
                resp = self.handle_deliver(req_id, params)
            else:
                resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()


def main():
    script_dir = Path(__file__).parent
    mold_path = script_dir / 'mold.json'
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str) if state_path_str else None
    rt = Runtime(mold_path, state_path)
    rt.run()


if __name__ == '__main__':
    main()
