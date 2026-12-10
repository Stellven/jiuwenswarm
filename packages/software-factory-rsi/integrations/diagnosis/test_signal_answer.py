"""Offline checks for the single-arm DeepAgent response format."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from signal_answer import SignalAnswer, complete_signal


class SignalFinalTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.final = {'finding': 'Release is unknown; /body/results/0 measured 10 tokens/s.',
                      'next_check': 'Ask Lab for a matched baseline.', 'proposed_fix': None}
        self.state = SignalAnswer(4096)
        self.meter = SimpleNamespace(started=1, calls=[{}], rounds=5)

    async def test_typed_result_survives_sdk_wrap_up(self):
        async def ask(query):
            await self.state.submit(**self.final)
            return {'result_type': 'error', 'output': 'Iteration budget exhausted.'}
        value = await complete_signal(self.state, 'original evidence', ask, self.meter)
        self.assertEqual(json.loads(value), self.final)
        self.assertEqual(self.state.source, 'tool')

    async def test_direct_answer_and_format_repair(self):
        draft = self.final['finding'] + ' ' + self.final['next_check']
        ask = AsyncMock(side_effect=[{'result_type': 'answer', 'output': draft},
                                     {'result_type': 'answer', 'output': json.dumps(self.final)}])
        logs = []
        value = await complete_signal(self.state, 'original evidence', ask, self.meter, logs)
        self.assertEqual(json.loads(value), self.final)
        self.assertIn(draft, ask.await_args.args[0])
        self.assertEqual(logs[0]['raw_excerpt'], draft)
        self.assertEqual(self.state.source, 'answer')

    async def test_invalid_fields_never_become_findings_or_create_an_extra_call_after_exhaustion(self):
        self.meter.rounds = 1
        for payload in (dict(self.final, proposed_fix='patch'), dict(self.final, extra='publish'),
                        dict(self.final, next_check=' '), {'finding': self.final['finding']}):
            ask = AsyncMock(return_value={'result_type': 'answer', 'output': json.dumps(payload)})
            self.assertFalse(await complete_signal(self.state, 'original evidence', ask, self.meter))
            ask.assert_awaited_once()

    async def test_failed_format_repair_preserves_bounded_debug_output(self):
        ask = AsyncMock(return_value={'result_type': 'answer', 'output': 'invalid' * 500})
        logs = []
        self.assertFalse(await complete_signal(self.state, 'evidence', ask, self.meter, logs))
        self.assertEqual(ask.await_count, 2)
        self.assertTrue(all(len(x['raw_excerpt']) == 1600 for x in logs))


if __name__ == '__main__':
    unittest.main()
