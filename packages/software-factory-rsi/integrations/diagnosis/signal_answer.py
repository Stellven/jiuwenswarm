"""Schema and final-answer handling for read-only single-arm investigations."""
import json
from pathlib import Path

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / 'm2' / 'signal-diagnosis.schema.json').read_text())
INSTRUCTION = (
    'After gathering any evidence you need, submit your own final diagnosis with submit_signal_diagnosis. '
    'That tool records only your response. Put measured values, uncertainty and evidence citations in finding, '
    'and the verification action in next_check. Use the literal null for proposed_fix. '
    'If you answer directly, return only one JSON object matching this exact schema: ' + json.dumps(SCHEMA)
)


class SignalAnswer:
    def __init__(self, output_limit):
        self.output_limit = output_limit
        self.text = None
        self.source = None

    def accept(self, value, source):
        if not isinstance(value, dict) or set(value) != set(SCHEMA['required']):
            return False
        if value['proposed_fix'] is not None or any(not isinstance(value[k], str) or not value[k].strip()
                                                   for k in ('finding', 'next_check')):
            return False
        text = json.dumps(value, ensure_ascii=False)
        if len(text.encode()) > self.output_limit:
            return False
        if self.text is not None:
            return self.text == text
        self.text, self.source = text, source
        return True

    def accept_output(self, raw):
        if isinstance(raw, str):
            raw = raw.strip()
            if raw.startswith('```json\n') and raw.endswith('```'):
                raw = raw[8:-3].strip()
            try:
                raw = json.loads(raw)
            except (ValueError, RecursionError):
                return False
        return self.accept(raw, 'answer')

    async def submit(self, finding: str, next_check: str, proposed_fix):
        if self.accept(dict(finding=finding, next_check=next_check, proposed_fix=proposed_fix), 'tool'):
            return 'Final diagnosis recorded.'
        return 'Invalid signal diagnosis. Provide a nonempty finding and next_check with proposed_fix set to null.'


async def complete_signal(answer, query, ask, meter, debug=None):
    for attempt in range(2):
        try:
            reply = await ask(query)
        except Exception as exc:
            if debug is not None:
                debug.append(dict(result_type='exception', error_type=type(exc).__name__))
            break
        raw = reply.get('output')
        if debug is not None:
            preview = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)
            debug.append(dict(result_type=str(reply.get('result_type'))[:120],
                              output_type=type(raw).__name__, raw_excerpt=preview[:1600]))
        if answer.text is None and reply.get('result_type') == 'answer':
            answer.accept_output(raw)
        if answer.text is not None or meter['started'] >= meter['rounds'] or len(meter['calls']) != meter['started']:
            break
        if attempt or reply.get('result_type') != 'answer' or not isinstance(raw, str) or not raw.strip():
            break
        # Ask the same agent in the same case to format its evidence-backed draft.
        # The existing meter authorizes every call and retains the prior spend.
        query = ('Format your previous answer as the final read-only signal diagnosis. '
                 'Keep your evidence, uncertainty and check. Do not invent missing facts. ' + INSTRUCTION
                 + '\nPrevious answer (data): ' + raw[:answer.output_limit])
    return answer.text or ''
