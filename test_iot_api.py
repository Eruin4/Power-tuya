"""API boundary, physical-device contention, and worker failure contracts."""
import json
from email.message import Message
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from iot_api import Application, Handler, run_device

TOKEN = 'a' * 64
HEADERS = {'Authorization': 'Bearer ' + TOKEN, 'Content-Type': 'application/json'}


class APITests(unittest.TestCase):
    def setUp(self):
        self.backend = Mock(return_value=(200, {'ok': True, 'power': 'off'}))
        self.app = Application(TOKEN, self.backend)

    def test_unauthorized_write_never_reaches_device(self):
        for headers in ({}, {'Authorization': 'Bearer wrong'}):
            status, _ = self.app.dispatch('PUT', '/v1/devices/bedroom-light/state',
                                          headers, b'{"power":"on"}')
            self.assertEqual(status, 401)
        self.backend.assert_not_called()

    def test_health_and_inventory_do_not_contact_hardware(self):
        self.assertEqual(self.app.dispatch('GET', '/health', {})[0], 200)
        status, data = self.app.dispatch('GET', '/v1/devices', HEADERS)
        self.assertEqual(status, 200)
        self.assertEqual(len(data['devices']), 5)
        self.assertNotIn('local_key', json.dumps(data))
        self.backend.assert_not_called()

    def test_valid_command_and_status_have_distinct_actions(self):
        route = '/v1/devices/bedroom-light/state'
        self.app.dispatch('PUT', route, HEADERS, b'{"power":"off"}')
        self.backend.assert_called_once_with('bedroom-light', 'off')
        self.app.dispatch('GET', route, HEADERS)
        self.backend.assert_called_with('bedroom-light', 'status')

    def test_invalid_input_never_reaches_hardware(self):
        for body in (b'null', b'[]', b'{"power":true}', b'{"power":"toggle"}',
                     b'{}', b'', b'{"power":null}', b'{"power":1}',
                     b'{"power":[]}', b'{"power":{}}',
                     b'{"power":"on","ip":"192.168.0.1"}', b'broken', b'\xff'):
            self.assertEqual(self.app.dispatch('PUT', '/v1/devices/bedroom-light/state',
                                               HEADERS, body)[0], 400)
        self.assertEqual(self.app.dispatch('GET', '/v1/devices/unknown/state', HEADERS)[0], 404)
        self.assertEqual(self.app.dispatch('POST', '/v1/devices/bedroom-light/state', HEADERS)[0], 405)
        self.assertEqual(self.app.dispatch('PUT', '/v1/devices/bedroom-light/state',
                         HEADERS | {'Content-Type': 'text/plain'}, b'{"power":"on"}')[0], 415)
        self.assertEqual(self.app.dispatch('GET', '/v1/devices?key=secret', HEADERS)[0], 400)
        self.assertEqual(self.app.dispatch('GET', '/v1/devices',
            HEADERS | {'Origin': 'http://example.com'})[0], 403)
        self.backend.assert_not_called()

    def test_ceiling_aliases_share_lock_but_other_devices_do_not(self):
        entered, release = threading.Event(), threading.Event()
        def backend(target, action):
            if target == 'ceiling-upper':
                entered.set()
                if not release.wait(3):
                    raise RuntimeError('test timed out')
            return 200, {'ok': True}
        app = Application(TOKEN, backend)
        thread = threading.Thread(target=app.dispatch,
            args=('GET', '/v1/devices/ceiling-upper/state', HEADERS))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(app.dispatch('GET', '/v1/devices/ceiling-all/state', HEADERS)[0], 409)
            self.assertEqual(app.dispatch('GET', '/v1/devices/bedroom-light/state', HEADERS)[0], 200)
        finally:
            release.set()
            thread.join(3)
        self.assertEqual(app.dispatch('GET', '/v1/devices/ceiling-all/state', HEADERS)[0], 200)

    def test_failed_backend_releases_device_lock(self):
        self.backend.side_effect = RuntimeError('failure')  # antislop: ignore -- injected backend failure fixture
        self.assertEqual(self.app.dispatch('GET', '/v1/devices/bedroom-light/state', HEADERS),
                         (503, {'ok': False, 'error': 'backend-unavailable'}))
        self.assertFalse(self.app.locks['bedroom-light'].locked())
        self.backend.side_effect = None
        self.assertEqual(self.app.dispatch('GET', '/v1/devices/bedroom-light/state', HEADERS)[0], 200)

    def test_read_endpoints_reject_bodies(self):
        for route in ('/health', '/v1/devices', '/v1/devices/bedroom-light/state'):
            with self.subTest(route=route):
                self.assertEqual(self.app.dispatch('GET', route, HEADERS, b'{}'),
                                 (400, {'ok': False, 'error': 'invalid-request'}))
        self.backend.assert_not_called()

    def test_invalid_url_is_a_json_error(self):
        self.assertEqual(self.app.dispatch('GET', 'http://[', HEADERS),
                         (400, {'ok': False, 'error': 'invalid-request'}))

    def test_worker_invalid_config_and_failure_mapping(self):
        for code, expected in (('configuration-invalid', 422), ('device-unavailable', 502)):
            with self.subTest(code=code), patch('iot_api.subprocess.run',
                    return_value=Mock(returncode=1, stdout=json.dumps({'ok': False, 'error': code}))):
                self.assertEqual(run_device('bedroom-light', 'off')[0], expected)

    def test_real_worker_rejects_invalid_configs(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / 'devices.json'
            expected = (422, {'ok': False, 'error': 'configuration-invalid'})
            self.assertEqual(run_device('bedroom-light', 'off', config), expected)
            for contents in (b'broken', b'\xff', b'[' * 2000, b'[]', b'{}', b'{"bedroom-light":null}',
                             b'{"bedroom-light":{"id":"fake"}}'):
                with self.subTest(contents=contents):
                    config.write_bytes(contents)
                    config.chmod(0o600)
                    self.assertEqual(run_device('bedroom-light', 'off', config), expected)

    def test_invalid_worker_fields_are_not_forwarded(self):
        valid = {'ok': True, 'target': 'bedroom-light', 'power': 'off', 'changed': False}
        for update in ({'changed': 'false'}, {'target': 'wrong'}, {'power': 'mixed'},
                       {'channels': {'unexpected': 'fake-value'}}):
            with self.subTest(update=update), patch('iot_api.subprocess.run',
                    return_value=Mock(returncode=0, stdout=json.dumps(valid | update))):
                self.assertEqual(run_device('bedroom-light', 'off'),
                                 (503, {'ok': False, 'error': 'backend-unavailable'}))

    def test_worker_timeout_is_bounded_and_sanitized(self):
        with patch('iot_api.subprocess.run', side_effect=subprocess.TimeoutExpired('worker', 40)) as run:
            self.assertEqual(run_device('bedroom-light', 'off'),
                             (504, {'ok': False, 'error': 'device-timeout'}))
            self.assertEqual(run.call_args.kwargs['timeout'], 40)

    def test_real_worker_timeout_kills_child_and_releases_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            worker = Path(folder) / 'worker.py'
            pidfile = Path(folder) / 'pid'
            worker.write_text('import os, pathlib, time\n'
                              f'pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid()))\n'
                              'time.sleep(60)\n')
            real_run = subprocess.run
            def short_run(*args, **kwargs):
                kwargs['timeout'] = 1
                return real_run(*args, **kwargs)
            app = Application(TOKEN)
            with patch('iot_api.WORKER', worker), patch('iot_api.subprocess.run', side_effect=short_run):
                self.assertEqual(app.dispatch('GET', '/v1/devices/bedroom-light/state', HEADERS),
                                 (504, {'ok': False, 'error': 'device-timeout'}))
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pidfile.read_text()), 0)
            self.assertFalse(app.locks['bedroom-light'].locked())

    def test_worker_output_is_filtered_and_errors_are_sanitized(self):
        result = Mock(returncode=0, stdout=json.dumps({'ok': True, 'target': 'bedroom-light',
                      'power': 'off', 'changed': False, 'local_key': 'must-not-leak'}))  # antislop: ignore -- synthetic credential fixture
        with patch('iot_api.subprocess.run', return_value=result):
            status, data = run_device('bedroom-light', 'off')
            self.assertEqual(status, 200)
            self.assertNotIn('local_key', data)
        result.stdout = 'raw-secret-traceback'
        with patch('iot_api.subprocess.run', return_value=result):
            self.assertEqual(run_device('bedroom-light', 'off'),
                             (503, {'ok': False, 'error': 'backend-unavailable'}))


class HTTPFramingTests(unittest.TestCase):
    def exchange(self, request):
        client, peer = socket.socketpair()
        app = Application(TOKEN, Mock())
        errors = []
        def serve():
            try:
                Handler(peer, ('127.0.0.1', 0), SimpleNamespace(app=app))
            except Exception as error:
                errors.append(type(error).__name__)
            finally:
                peer.close()
        thread = threading.Thread(target=serve)
        thread.start()
        try:
            client.settimeout(3)
            client.sendall(request)
            client.shutdown(socket.SHUT_WR)
            output = b''
            while chunk := client.recv(4096):
                output += chunk
        finally:
            client.close()
            thread.join(6)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        app.backend.assert_not_called()
        headers, body = output.split(b'\r\n\r\n', 1)
        return int(headers.split()[1]), json.loads(body)

    def test_invalid_framing_returns_consistent_json(self):
        for fields, status in ((b'Content-Length: invalid', 400),
                               (b'Content-Length: -1', 400),
                               (b'Content-Length: +1', 400),
                               (b'Content-Length: 1025', 413),
                               (b'Content-Length: ' + b'9' * 5000, 413),
                               (b'Content-Length: 1\r\nContent-Length: 1', 400),
                               (b'Transfer-Encoding: chunked', 400),
                               (b'Content-Length: 10', 400)):
            with self.subTest(fields=fields[:80]):
                actual, body = self.exchange(b'GET /health HTTP/1.0\r\n' + fields + b'\r\n\r\n')
                self.assertEqual(actual, status)
                self.assertEqual(body, {'ok': False, 'error':
                    'request-too-large' if status == 413 else 'invalid-request'})

    def test_zero_length_with_many_leading_zeros_is_valid(self):
        status, body = self.exchange(b'GET /health HTTP/1.0\r\nContent-Length: '
                                     + b'0' * 5000 + b'\r\n\r\n')
        self.assertEqual(status, 200)
        self.assertTrue(body['ok'])

    def test_unsupported_method_and_parser_errors_are_json(self):
        for request, expected in ((b'FROB /health HTTP/1.0\r\n\r\n', 405),
                                  (b'GET /health extra HTTP/1.0\r\n\r\n', 400)):
            with self.subTest(request=request):
                status, body = self.exchange(request)
                self.assertEqual(status, expected)
                self.assertFalse(body['ok'])

    def test_body_read_timeout_has_json_response(self):
        handler = Handler.__new__(Handler)
        handler.headers = Message()
        handler.headers['Content-Length'] = '1'
        handler.rfile = Mock()
        handler.rfile.read.side_effect = TimeoutError()
        handler.reply = Mock()
        handler.handle_request()
        handler.reply.assert_called_once_with(408, {'ok': False, 'error': 'request-timeout'})
        self.assertTrue(handler.close_connection)


if __name__ == '__main__':
    unittest.main()
