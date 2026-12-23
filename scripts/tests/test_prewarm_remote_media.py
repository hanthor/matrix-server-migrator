import contextlib
import http.server
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.parse

spec = importlib.util.spec_from_file_location(
    'prewarm_remote_media', Path(__file__).resolve().parents[1] / 'prewarm-remote-media.py')
prewarm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prewarm)

PREFIX = '/_matrix/client/v1/media/download/'


class Prewarm(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'token').write_text('fixture-token\n')
        self.requests = requests = []
        self.statuses = statuses = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get('Authorization')))
                origin, media_id = self.path.removeprefix(PREFIX).split('/')
                status = statuses.get(origin, statuses.get(media_id, 200))
                self.send_response(status)
                if status == 302:
                    self.send_header('Location', PREFIX + 'elsewhere.example/redirected')
                self.send_header('Content-Length', '4')
                self.end_headers()
                self.wfile.write(b'blob')

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f'http://127.0.0.1:{server.server_port}'

    def run_tool(self, rows, *extra):
        (self.root / 'media.csv').write_text(''.join(row + '\n' for row in rows))
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = prewarm.main([
                str(self.root / 'media.csv'), '--base-url', self.base,
                '--token-file', str(self.root / 'token'), '--state', str(self.root / 'state'),
                '--workers', '1', '--delay', '0', *extra])
        return code, json.loads(output.getvalue())

    def media_ids(self):
        return [urllib.parse.unquote(path.rsplit('/', 1)[1]) for path, _ in self.requests]

    def test_requests_each_row_in_order_with_the_token(self):
        code, report = self.run_tool(['a.example:8448,one,4', 'b.example,t/w o?,'])
        self.assertEqual((code, report['warmed']), (0, 2))
        self.assertEqual(self.requests, [
            (PREFIX + 'a.example:8448/one', 'Bearer fixture-token'),
            (PREFIX + 'b.example/t%2Fw%20o%3F', 'Bearer fixture-token')])

    def test_rerun_retries_failures_but_not_warmed_rows(self):
        self.statuses['gone'] = 404
        rows = ['a.example,one,4', 'a.example,gone,4']
        code, report = self.run_tool(rows)
        self.assertEqual((code, report['warmed'], report['failed']), (0, 1, 1))
        self.requests.clear()
        code, report = self.run_tool(rows)
        self.assertEqual(self.media_ids(), ['gone'])
        self.assertEqual((report['already_warmed'], report['warmed']), (1, 0))

    def test_limit_counts_only_pending_rows_and_large_rows_are_skipped(self):
        rows = ['a.example,one,4', 'a.example,huge,101', 'a.example,two,4', 'a.example,three,4']
        self.run_tool(rows, '--limit', '1', '--max-item-bytes', '100')
        code, report = self.run_tool(rows, '--limit', '1', '--max-item-bytes', '100')
        self.assertEqual(self.media_ids(), ['one', 'two'])
        self.assertEqual((code, report['too_large']), (0, 1))

    def test_unresponsive_origin_does_not_hold_up_others(self):
        self.statuses['dead.example'] = 404
        rows = [f'dead.example,{n},4' for n in range(5)] + ['b.example,live,4']
        code, report = self.run_tool(rows, '--origin-failures', '2')
        self.assertEqual(self.media_ids(), ['0', '1', 'live'])
        self.assertEqual((code, report['failed'], report['origin_skipped'], report['warmed']), (0, 2, 3, 1))

    def test_success_resets_the_origin_failure_count(self):
        self.statuses.update(gone1=404, gone2=404)
        rows = ['a.example,gone1,4', 'a.example,one,4', 'a.example,gone2,4', 'a.example,two,4']
        _, report = self.run_tool(rows, '--origin-failures', '2')
        self.assertEqual((report['warmed'], report['origin_skipped']), (2, 0))

    def test_spindle_side_failures_stop_the_run(self):
        for status in (302, 401, 429, 500):
            with self.subTest(status=status):
                self.requests.clear()
                self.statuses['bad'] = status
                code, report = self.run_tool(['a.example,bad,4', 'a.example,after,4'])
                self.assertEqual(self.media_ids(), ['bad'])
                self.assertEqual(code, 2)
                self.assertIn(str(status), report['stopped'])

    def test_unreachable_spindle_stops_the_run(self):
        self.base = 'http://127.0.0.1:1'
        code, report = self.run_tool(['a.example,one,4', 'a.example,two,4'])
        self.assertEqual((code, report['failed']), (2, 0))
        self.assertTrue(report['stopped'])

    def test_token_is_never_sent_over_plain_remote_http(self):
        for base in ('http://matrix.example', 'http://localhost.example', 'ftp://127.0.0.1',
                     'https://user@matrix.example', 'https://matrix.example/path'):
            with self.subTest(base=base), self.assertRaises(SystemExit):
                self.base = base
                self.run_tool(['a.example,one,4'])


if __name__ == '__main__':
    unittest.main()
