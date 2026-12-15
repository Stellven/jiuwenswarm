"""Scheduler progress recorded before model and tool dispatch."""
from contextvars import ContextVar


CLIENT_REQUEST_HEADER = 'X-Client-Request-Id'
active = ContextVar('scheduler_progress', default=None)


def replay_risk(records, *, interrupted):
    """Return the IDs that need reconciliation after a turn stops."""
    models, tools = {}, {}
    for record in records:
        phase, call_id = record['phase'], record['call_id']
        if phase == 'model_started':
            models[call_id] = True
        elif phase in ('model_replied', 'model_not_submitted'):
            models.pop(call_id, None)
        elif phase == 'tool_dispatched':
            tools[call_id] = True
        elif phase == 'tool_returned':
            tools[call_id] = False
    tool_ids = [call_id for call_id, pending in tools.items() if interrupted or pending]
    if models or tool_ids:
        return dict(client_request_ids=list(models), tool_call_ids=tool_ids)


class TurnProgress:
    def __init__(self, home, task_id, node_id, attempt, mode, check_id, token):
        self.home = home
        self.task_id = task_id
        self.scope = (node_id, attempt, mode, check_id)
        self.token = token
        self.records = []
        self.unavailable = False

    def record(self, phase, call_id):
        if self.unavailable:
            raise RuntimeError('Scheduler dispatch evidence is unavailable')
        values = dict(phase=phase, call_id=call_id)
        if self.token:
            from .scheduler import record_turn_progress
            from .store import Store

            try:
                with Store(self.home) as store:
                    record_turn_progress(store, self.task_id, self.token, self.scope, values)
            except Exception:
                # A tool wrapper can catch its error and propose another model call.
                # This turn must stop using dispatch after any write-ahead failure.
                self.unavailable = True
                raise
        self.records.append(values)
