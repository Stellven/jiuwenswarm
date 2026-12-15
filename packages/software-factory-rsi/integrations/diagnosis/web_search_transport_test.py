"""Offline transport checks for the restricted Diagnosis search route."""
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import web_search


class SearchTransportTest(unittest.TestCase):
    @patch.dict('os.environ', {
        'FREE_SEARCH_BING_ENABLED': '1',
        'FREE_SEARCH_DDG_URL': 'http://unknown.invalid/',
        'HTTP_PROXY': 'http://unknown.invalid/',
        'JIUWENSWARM_SSL_VERIFY': '0',
    })
    @patch('requests.Session')
    def test_scoped_fallback(self, session_factory):
        session = session_factory.return_value.__enter__.return_value
        session.get.side_effect = [
            MagicMock(status_code=202, text='challenge'),
            MagicMock(status_code=200, text='## [Primary source](https://example.org/bench)\n\n[Describe warmup repetitions](https://example.org/bench)'),
        ]
        result = web_search.search_web('llama.cpp benchmark warmup')
        self.assertEqual(result['provider'], 'duckduckgo-jina')
        self.assertEqual(result['results'][0]['snippet'], 'Describe warmup repetitions')
        self.assertFalse(session.trust_env)
        destinations = [urlsplit(call.args[0]) for call in session.get.call_args_list]
        self.assertEqual([(u.scheme,u.netloc) for u in destinations],
                         [('https','html.duckduckgo.com'),('https','r.jina.ai')])
        self.assertEqual(destinations[1].path, '/https://duckduckgo.com/html/')
        for call in session.get.call_args_list:
            self.assertTrue(call.kwargs['verify'])
            self.assertFalse(call.kwargs['allow_redirects'])

    @patch.dict('os.environ', {'FREE_SEARCH_BING_ENABLED':'1'})
    @patch('requests.Session')
    def test_redirects_fail_without_third_provider(self, session_factory):
        session = session_factory.return_value.__enter__.return_value
        session.get.return_value = MagicMock(status_code=302, headers={'Location':'https://unknown.invalid/'})
        with self.assertRaises(RuntimeError):
            web_search.search_web('llama.cpp warmup')
        self.assertEqual(session.get.call_count, 2)
        self.assertEqual(web_search.search_web('some private task')['status'], 'rejected')
        self.assertEqual(session.get.call_count, 2)


if __name__ == '__main__':
    unittest.main()
