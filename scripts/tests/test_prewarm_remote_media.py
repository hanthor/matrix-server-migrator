import contextlib
import http.server
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
import urllib.parse

spec = importlib.util.spec_from_file_location(
    'prewarm_remote_media', Path(__file__).resolve().parents[1] / 'prewarm-remote-media.py')
prewarm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prewarm)

PREFIX = '/_matrix/client/v1/media/download/'
VERSIONS = '/_matrix/client/versions'


class Prewarm(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'token').write_text('fixture-token\n')
        self.requests = requests = []
        self.statuses = statuses = {}
        self.probes = probes = []
        self.release = release = threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == VERSIONS:
                    probes.append(self.headers.get('Authorization'))
                    self.send_response(statuses.get(VERSIONS, 200))
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                requests.append((self.path, self.headers.get('Authorization')))
                origin, media_id = self.path.removeprefix(PREFIX).split('/')
                status = statuses.get(origin, statuses.get(media_id, 200))
                if status == 'hang':
                    release.wait(10)
                    self.close_connection = True
                    return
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
        self.addCleanup(release.set)
        self.base = f'http://127.0.0.1:{server.server_port}'

    def run_tool(self, rows, *extra):
        (self.root / 'media.csv').write_text(''.join(row + '\n' for row in rows))
        output = io.StringIO()
        self.errors = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(self.errors):
            code = prewarm.main([
                str(self.root / 'media.csv'), '--base-url', self.base,
                '--token-file', str(self.root / 'token'), '--state', str(self.root / 'state'),
                '--workers', '1', '--delay', '0', *extra])
        return code, json.loads(output.getvalue())

    def rejected(self, rows, *extra):
        """Run with unusable input; return the error, after checking nothing was sent."""
        with self.assertRaises(SystemExit) as raised:
            self.run_tool(rows, *extra)
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.requests, [])
        return self.errors.getvalue()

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

    def test_resumes_from_a_damaged_state_file(self):
        rows = ['a.example,one,4', 'a.example,two,4', 'a.example,three,4']
        for damage in (b'["a.example", "tw', b'\n', b'\0\0\0', b'\xff\n', b'7\n',
                       b'["a.example"]\n', b'[["a.example"], "two"]\n'):
            with self.subTest(damage=damage):
                self.requests.clear()
                (self.root / 'state').write_bytes(b'["a.example", "one"]\n' + damage)
                code, report = self.run_tool(rows)
                self.assertEqual((code, report['already_warmed']), (0, 1))
                self.assertEqual(self.media_ids(), ['two', 'three'])
                # The first new record must not be joined to the partial line.
                _, report = self.run_tool(rows)
                self.assertEqual(report['already_warmed'], 3)

    def test_blank_csv_lines_are_ignored(self):
        code, report = self.run_tool(['a.example,one,4', '', '  ', 'a.example,two,4', ''])
        self.assertEqual((code, report['selected']), (0, 2))
        self.assertEqual(self.media_ids(), ['one', 'two'])

    def test_malformed_csv_rows_are_reported_by_line(self):
        for row in ('a.example,two', 'a.example,two,4,5', 'a.example,two,big', 'a.example,two,-1',
                    ',two,4', 'a.example,,4', 'media_origin,media_id,media_length'):
            with self.subTest(row=row):
                self.assertIn('line 3', self.rejected(['a.example,one,4', '', row]))

    def test_unusable_files_are_reported_without_the_token(self):
        rows = ['a.example,one,4']
        self.assertIn('absent', self.rejected(rows, '--token-file', str(self.root / 'absent')))
        self.assertIn('absent', self.rejected(rows, '--state', str(self.root / 'absent' / 'state')))
        for token in ('', 'secret\nsecond', 'secr\u00e9t'):
            with self.subTest(token=token):
                (self.root / 'token').write_text(token, encoding='utf-8')
                error = self.rejected(rows)
                self.assertIn('token', error)
                self.assertNotIn('secr', error)

    def test_default_size_limit_is_spindles(self):
        limit = 50 * 1024 * 1024
        code, report = self.run_tool([f'a.example,fits,{limit}', f'a.example,over,{limit + 1}'])
        self.assertEqual(self.media_ids(), ['fits'])
        self.assertEqual((code, report['too_large']), (0, 1))

    def test_files_spindle_finds_too_large_do_not_count_against_the_origin(self):
        self.statuses.update(big1=413, big2=413)
        rows = ['a.example,big1,', 'a.example,big2,', 'a.example,one,4']
        code, report = self.run_tool(rows, '--origin-failures', '1')
        self.assertEqual((code, report['too_large'], report['failed'], report['warmed']), (0, 2, 0, 1))

    def test_ip_literal_origins_keep_their_brackets(self):
        self.run_tool(['[2001:db8::1]:8448,one,4', '192.0.2.1:8448,two,4'])
        self.assertEqual([path for path, _ in self.requests], [
            PREFIX + '[2001:db8::1]:8448/one', PREFIX + '192.0.2.1:8448/two'])

    def test_failures_of_one_file_do_not_stop_the_run(self):
        for status in (400, 404, 502, 504, 'hang'):
            with self.subTest(status=status), mock.patch.object(prewarm, 'TIMEOUT', 0.5):
                self.requests.clear()
                self.probes.clear()
                (self.root / 'state').unlink(missing_ok=True)
                self.statuses['bad'] = status
                code, report = self.run_tool(['a.example,bad,4', 'a.example,after,4'])
                self.assertEqual(self.media_ids(), ['bad', 'after'])
                self.assertEqual((code, report['failed'], report['warmed']), (0, 1, 1))
                # Only a possible proxy answer needs the check, which has no token.
                self.assertEqual(self.probes, [] if status in (400, 404) else [None])

    def test_gateway_failures_stop_the_run_when_spindle_is_down(self):
        self.statuses[VERSIONS] = 502
        for status in (502, 504, 'hang'):
            with self.subTest(status=status), mock.patch.object(prewarm, 'TIMEOUT', 0.5):
                self.requests.clear()
                self.statuses['bad'] = status
                code, report = self.run_tool(['a.example,bad,4', 'b.example,after,4'])
                self.assertEqual(self.media_ids(), ['bad'])
                self.assertEqual((code, report['failed']), (2, 0))
                self.assertIn('versions', report['stopped'])

    def test_unwritable_state_stops_the_run_with_a_report(self):
        state = mock.Mock()
        state.write.side_effect = OSError(28, 'No space left on device')
        counts, stopped = prewarm.prewarm(
            [('a.example', 'one'), ('a.example', 'two')], state, lambda *row: 'warmed', 1, 0, 10)
        self.assertEqual(counts['warmed'], 1)
        self.assertIn('No space left', stopped)


if __name__ == '__main__':
    unittest.main()
