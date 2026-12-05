"""The stateless maintenance responder answers 503 to everything public."""
import http.client
import importlib.util
import json
import os
from pathlib import Path
import socket
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/production-cutover/maintenance-server.py'
PUBLIC = 'matrix.example.test'
AUTH = 'auth.example.test'


def load(public_hosts):
    # PUBLIC_HOSTS is read once at import, so each environment needs its own load.
    with mock.patch.dict(os.environ, {'PUBLIC_HOSTS': public_hosts}):
        spec = importlib.util.spec_from_file_location('maintenance_server', SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class MaintenanceServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load(f'{PUBLIC},{AUTH.upper()}.')
        cls.server = cls.module.QuietServer(('127.0.0.1', 0), cls.module.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(5)

    def request(self, method, path, host=PUBLIC, body=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            connection.request(method, path, body=body,
                               headers={'Host': host, **(headers or {})})
            response = connection.getresponse()
            return response, response.read()
        finally:
            connection.close()

    def assert_maintenance(self, response, data, method='GET'):
        self.assertEqual(response.status, 503)
        self.assertEqual(response.getheader('Retry-After'), '60')
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')
        self.assertEqual(response.getheader('Access-Control-Allow-Origin'), '*')
        self.assertEqual(response.getheader('Content-Type'), 'application/json; charset=utf-8')
        if method == 'HEAD':
            self.assertEqual(data, b'')
        else:
            self.assertEqual(json.loads(data)['errcode'], 'M_UNKNOWN')
            self.assertEqual(int(response.getheader('Content-Length')), len(data))

    def test_every_method_gets_503_with_matrix_error_json(self):
        for method in ('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'TRACE', 'PROPFIND'):
            with self.subTest(method=method):
                body = None if method in ('GET', 'HEAD') else b'payload'
                response, data = self.request(method, '/_matrix/client/v3/sync', body=body)
                self.assert_maintenance(response, data, method)

    def test_error_body_is_the_fixed_matrix_error(self):
        _, data = self.request('GET', '/_matrix/client/v3/sync')
        self.assertEqual(data, self.module.ERROR)
        self.assertEqual(set(json.loads(data)), {'errcode', 'error'})

    def test_request_secrets_are_never_echoed(self):
        response, data = self.request(
            'POST', '/_matrix/client/v3/login?access_token=URL_SENTINEL',
            body=b'BODY_SENTINEL', headers={'Authorization': 'Bearer HEADER_SENTINEL'})
        self.assert_maintenance(response, data, 'POST')
        for sentinel in (b'URL_SENTINEL', b'BODY_SENTINEL', b'HEADER_SENTINEL'):
            self.assertNotIn(sentinel, data)
        self.assertFalse(any(b'SENTINEL' in value.encode() for _, value in response.getheaders()))

    def test_ready_is_200_only_for_non_public_hosts(self):
        for method in ('GET', 'HEAD'):
            with self.subTest(method=method):
                response, data = self.request(method, '/ready', host='maintenance.internal')
                self.assertEqual(response.status, 200)
                self.assertEqual(data, b'' if method == 'HEAD' else b'{"ready":true}')

    def test_ready_on_a_public_host_is_503(self):
        response, data = self.request('GET', '/ready', host=PUBLIC)
        self.assert_maintenance(response, data)

    def test_public_host_match_ignores_case_trailing_dot_and_port(self):
        for host in (AUTH, AUTH.upper(), AUTH + '.', AUTH + ':8443', PUBLIC.upper() + '.:80'):
            with self.subTest(host=host):
                response, data = self.request('GET', '/ready', host=host)
                self.assert_maintenance(response, data)

    def test_ready_query_string_does_not_change_the_path(self):
        response, _ = self.request('GET', '/ready?probe=1', host='maintenance.internal')
        self.assertEqual(response.status, 200)

    def test_ready_post_and_other_paths_stay_503_on_internal_host(self):
        for method, path in (('POST', '/ready'), ('GET', '/readyz'), ('GET', '/')):
            with self.subTest(method=method, path=path):
                response, data = self.request(method, path, host='maintenance.internal',
                                              body=b'x' if method == 'POST' else None)
                self.assert_maintenance(response, data, method)

    def test_missing_host_header_is_not_public_and_ready_is_200(self):
        with socket.create_connection(('127.0.0.1', self.port), timeout=5) as raw:
            raw.sendall(b'GET /ready HTTP/1.1\r\nConnection: close\r\n\r\n')
            data = b''
            while chunk := raw.recv(4096):
                data += chunk
        self.assertTrue(data.startswith(b'HTTP/1.1 200'))

    def test_options_preflight_is_204_with_cors_headers(self):
        response, data = self.request(
            'OPTIONS', '/_matrix/client/v3/login',
            headers={'Origin': 'https://client.example.invalid',
                     'Access-Control-Request-Headers': 'authorization'})
        self.assertEqual(response.status, 204)
        self.assertEqual(data, b'')
        self.assertIn('Authorization', response.getheader('Access-Control-Allow-Headers'))
        self.assertIn('OPTIONS', response.getheader('Access-Control-Allow-Methods'))
        self.assertEqual(response.getheader('Access-Control-Expose-Headers'), 'Retry-After')

    def test_connection_is_closed_after_each_response(self):
        response, _ = self.request('GET', '/anything')
        self.assertEqual(response.getheader('Connection'), 'close')

    def test_expect_100_continue_is_rejected_before_the_body(self):
        with socket.create_connection(('127.0.0.1', self.port), timeout=5) as raw:
            raw.sendall(b'POST /_matrix/media/v3/upload HTTP/1.1\r\n'
                        b'Host: matrix.example.test\r\nExpect: 100-continue\r\n'
                        b'Content-Length: 99999999\r\n\r\n')
            data = raw.recv(4096)
        self.assertTrue(data.startswith(b'HTTP/1.1 503'))
        self.assertNotIn(b'100 Continue', data)

    def test_handler_never_logs(self):
        handler = self.module.Handler.__new__(self.module.Handler)
        self.assertIsNone(handler.log_message('%s', 'secret'))
        self.assertIsNone(handler.log_error('%s', 'secret'))

    def test_unknown_non_do_attribute_still_raises(self):
        handler = self.module.Handler.__new__(self.module.Handler)
        with self.assertRaises(AttributeError):
            handler.not_a_verb

    def test_empty_public_hosts_makes_no_host_public(self):
        module = load('')
        self.assertEqual(module.PUBLIC_HOSTS, set())

    def test_public_hosts_are_lowercased_stripped_and_blank_entries_dropped(self):
        module = load('A.Example.,,b.example')
        self.assertEqual(module.PUBLIC_HOSTS, {'a.example', 'b.example'})


if __name__ == '__main__':
    unittest.main()
