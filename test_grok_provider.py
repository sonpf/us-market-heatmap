"""Unit tests for grok_provider and report schema validation using a local mock server."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
import unittest

from codex_automation import report_schema, valid_report
from grok_provider import run_grok


class _MockXAIHandler(BaseHTTPRequestHandler):
    response_status = 200
    response_body = {}
    last_request = None
    last_auth = None

    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        raw = self.rfile.read(length)
        type(self).last_request = json.loads(raw.decode('utf-8'))
        type(self).last_auth = self.headers.get('Authorization')
        self.send_response(type(self).response_status)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(type(self).response_body).encode('utf-8'))

    def log_message(self, format, *args):
        return


class GrokProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(('127.0.0.1', 0), _MockXAIHandler)
        cls.base_url = 'http://127.0.0.1:%d/v1' % cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_missing_api_key(self):
        res = run_grok('test prompt', api_key='', base_url=self.base_url)
        self.assertFalse(res.ok)
        self.assertEqual(res.error, 'missing_xai_api_key')

    def test_valid_structured_report(self):
        report = {
            'date': '2026-12-05',
            'title': '12/5 · Tech rally leads S&P 500 higher',
            'body': 'Summary line\nDetails here.',
            'reasons': {'AAPL': 'Strong iPhone demand', 'NVDA': 'AI chip guidance'},
        }
        _MockXAIHandler.response_status = 200
        _MockXAIHandler.response_body = {
            'choices': [{'message': {'content': json.dumps(report)}}],
            'usage': {'prompt_tokens': 120, 'completion_tokens': 80},
        }
        schema = report_schema({'AAPL', 'NVDA'})
        res = run_grok('daily prompt', api_key='test-key', model='grok-4',
                       base_url=self.base_url, schema=schema)
        self.assertTrue(res.ok)
        self.assertTrue(valid_report(res.value, '2026-12-05', {'AAPL', 'NVDA'}))
        self.assertEqual(_MockXAIHandler.last_auth, 'Bearer test-key')
        self.assertEqual(_MockXAIHandler.last_request['model'], 'grok-4')
        self.assertEqual(_MockXAIHandler.last_request['response_format']['type'], 'json_schema')

    def test_strips_markdown_code_fence(self):
        report = {
            'date': '2026-12-05',
            'title': 'Weekly wrap',
            'body': 'Summary line',
            'reasons': {},
        }
        _MockXAIHandler.response_status = 200
        _MockXAIHandler.response_body = {
            'choices': [{'message': {'content': '```json\n' + json.dumps(report) + '\n```'}}],
        }
        res = run_grok('weekly prompt', api_key='test-key', base_url=self.base_url)
        self.assertTrue(res.ok)
        self.assertTrue(valid_report(res.value, '2026-12-05', set()))

    def test_http_error_does_not_leak_key(self):
        _MockXAIHandler.response_status = 429
        _MockXAIHandler.response_body = {'error': 'rate_limited'}
        res = run_grok('prompt', api_key='secret-xyz', base_url=self.base_url)
        self.assertFalse(res.ok)
        self.assertEqual(res.error, 'http_429')
        self.assertNotIn('secret-xyz', res.error)

    def test_malformed_json_rejected(self):
        _MockXAIHandler.response_status = 200
        _MockXAIHandler.response_body = {
            'choices': [{'message': {'content': 'not-json-at-all'}}],
        }
        res = run_grok('prompt', api_key='test-key', base_url=self.base_url)
        self.assertFalse(res.ok)
        self.assertEqual(res.error, 'invalid_report_json')


if __name__ == '__main__':
    unittest.main()
