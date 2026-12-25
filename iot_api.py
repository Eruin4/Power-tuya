"""Local authenticated IoT API with one operation per physical device."""
import argparse
from contextlib import ExitStack
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
from urllib.parse import urlsplit

from iot_client import TOKEN_PATH, read_token
from iot_registry import TARGETS, device_list
from tuya_control import DEFAULT_CONFIG

LOG = logging.getLogger('iot-api')
WORKER = Path(__file__).with_name('iot_backend.py')
MAX_WORKER_FRAME = 4096


def worker_reply(result, target, succeeded):
    if not isinstance(result, dict):
        raise ValueError()
    if result.get('ok') is True and succeeded:
        # Keep the public response independent of raw Tuya responses.
        if (result.get('target') != target or type(result.get('changed')) is not bool
                or result.get('power') not in ('on', 'off', 'mixed')):
            raise ValueError()
        if target.startswith('ceiling-'):
            channels = {'ceiling-upper': {'1'}, 'ceiling-lower': {'2'},
                        'ceiling-all': {'1', '2'}}[target]
            values = result.get('channels')
            if (not isinstance(values, dict) or set(values) != channels
                    or any(value not in ('on', 'off') for value in values.values())):
                raise ValueError()
        elif 'channels' in result or result['power'] == 'mixed':
            raise ValueError()
        return 200, {k: result[k] for k in ('ok', 'target', 'power', 'changed', 'channels')
                     if k in result}
    if result.get('error') == 'configuration-invalid':
        return 422, {'ok': False, 'error': 'configuration-invalid'}
    return 502, {'ok': False, 'error': 'device-unavailable'}


def run_device(target, action, config=DEFAULT_CONFIG):
    try:
        proc = subprocess.run([sys.executable, str(WORKER), '--config', str(config),
                               target, action], capture_output=True, text=True, timeout=40)
        return worker_reply(json.loads(proc.stdout), target, proc.returncode == 0)
    except subprocess.TimeoutExpired:
        return 504, {'ok': False, 'error': 'device-timeout'}
    except (OSError, ValueError, TypeError, RecursionError):
        return 503, {'ok': False, 'error': 'backend-unavailable'}


class ResidentBackend:
    def __init__(self, broker, config):
        self.broker = broker.resolve()
        self.config = config
        self.process = None
        self.address = None
        self.lock = threading.Lock()
        self.closed = False

    def _address(self):
        with self.lock:
            if self.closed:
                raise OSError('Device backend is closed')
            if self.process is not None:
                if self.process.poll() is None:
                    return self.address
                self.process.stdin.close()
            address = '\0power-tuya-' + secrets.token_hex(16)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(address)
                listener.listen()
                fd = listener.fileno()
                self.process = subprocess.Popen([
                    str(self.broker), str(fd), sys.executable, str(WORKER), str(self.config),
                    *(f'{target}={group}' for target, (group, _) in TARGETS.items()),
                ], stdin=subprocess.PIPE, pass_fds=(fd,))
            self.address = address
            return address

    def __call__(self, target, action):
        try:
            address = self._address()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(42)
                connection.connect(address)
                frame = json.dumps({'target': target, 'action': action}).encode() + b'\n'
                connection.sendall(frame)
                with connection.makefile('rb') as stream:
                    response = stream.readline(MAX_WORKER_FRAME + 1)
            if len(response) > MAX_WORKER_FRAME or not response.endswith(b'\n'):
                raise ValueError()
            result = json.loads(response)
            if isinstance(result, dict) and result.get('ok') is False:
                code = result.get('error')
                statuses = {'device-busy': 409, 'backend-unavailable': 503, 'device-timeout': 504}
                if isinstance(code, str) and code in statuses:
                    return statuses[code], {'ok': False, 'error': code}
            return worker_reply(result, target, True)
        except (OSError, ValueError, TypeError, RecursionError):
            return 503, {'ok': False, 'error': 'backend-unavailable'}

    def close(self):
        with self.lock:
            self.closed = True
            if self.process is not None:
                self.process.stdin.close()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()


class Application:
    def __init__(self, token, backend=run_device):
        self.token = token
        self.backend = backend
        self.locks = {group: threading.Lock() for group, _ in TARGETS.values()}

    def dispatch(self, method, path, headers, body=b''):
        def fail(status, code):
            return status, {'ok': False, 'error': code}
        try:
            route = urlsplit(path)
        except ValueError:
            return fail(400, 'invalid-request')
        if route.query or route.fragment or route.scheme or route.netloc:
            return fail(400, 'invalid-request')
        if headers.get('Origin'):
            return fail(403, 'browser-origin-not-allowed')
        if method == 'GET' and body:
            return fail(400, 'invalid-request')
        if method == 'GET' and path == '/health':
            return 200, {'ok': True, 'service': 'iot-api'}
        auth = headers.get('Authorization', '')
        if not hmac.compare_digest(auth.encode(), ('Bearer ' + self.token).encode()):
            return fail(401, 'unauthorized')
        if path == '/v1/devices':
            if method != 'GET':
                return fail(405, 'method-not-allowed')
            return 200, {'ok': True, 'devices': device_list()}
        parts = path.split('/')
        if len(parts) != 5 or parts[1:3] != ['v1', 'devices'] or parts[4] != 'state':
            return fail(404, 'not-found')
        target = parts[3]
        if target not in TARGETS:
            return fail(404, 'unknown-device')
        if method == 'GET':
            action = 'status'
        elif method == 'PUT':
            if headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
                return fail(415, 'json-required')
            try:
                payload = json.loads(body)
                if not isinstance(payload, dict) or set(payload) != {'power'}:
                    raise ValueError()
                action = payload['power']
                if action not in ('on', 'off'):
                    raise ValueError()
            except (ValueError, TypeError, RecursionError):
                return fail(400, 'invalid-request')
        else:
            return fail(405, 'method-not-allowed')
        lock = self.locks[TARGETS[target][0]]
        if not lock.acquire(blocking=False):
            return fail(409, 'device-busy')
        try:
            try:
                status, result = self.backend(target, action)
            except Exception:
                return fail(503, 'backend-unavailable')
            LOG.info('target=%s action=%s status=%s power=%s error=%s', target, action,
                     status, result.get('power', '-'), result.get('error', '-'))
            return status, result
        finally:
            lock.release()


class Handler(BaseHTTPRequestHandler):
    server_version = 'IoTAPI/1'

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def handle_request(self):
        try:
            if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) > 1:
                self.reply(400, {'ok': False, 'error': 'invalid-request'})
                return
            length = self.headers.get('Content-Length', '0').strip(' \t')
            if not length.isascii() or not length.isdecimal():
                self.reply(400, {'ok': False, 'error': 'invalid-request'})
                return
            length = length.lstrip('0') or '0'
            if len(length) > 4 or int(length) > 1024:
                self.reply(413, {'ok': False, 'error': 'request-too-large'})
                return
            size = int(length)
            body = self.rfile.read(size)
            if len(body) != size:
                self.reply(400, {'ok': False, 'error': 'invalid-request'})
                return
            status, result = self.server.app.dispatch(self.command, self.path, self.headers, body)
            self.reply(status, result)
        except TimeoutError:
            try:
                self.reply(408, {'ok': False, 'error': 'request-timeout'})
            except OSError:
                LOG.warning('Cannot send request-timeout response; client connection closed')
            self.close_connection = True
        except OSError:
            self.close_connection = True

    do_GET = do_PUT = do_POST = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = handle_request

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler otherwise emits HTML for parser/method errors.
        if code == 501:
            self.reply(405, {'ok': False, 'error': 'method-not-allowed'})
        else:
            self.reply(code, {'ok': False, 'error': 'invalid-request'})

    def reply(self, status, result):
        body = json.dumps(result).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        if status == 401:
            self.send_header('WWW-Authenticate', 'Bearer')
        if status == 409:
            self.send_header('Retry-After', '1')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)
        self.close_connection = True

    def log_message(self, format, *args):
        # Device actions are logged above; request headers and tokens are never logged.
        pass  # antislop: ignore -- intentional BaseHTTPRequestHandler logging override


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8091)
    parser.add_argument('--token-file', type=Path, default=TOKEN_PATH)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    parser.add_argument('--worker-broker', type=Path, help='Rust broker for resident device workers')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    token = read_token(args.token_file)
    with ExitStack() as stack:
        if args.worker_broker is not None:
            if not args.worker_broker.is_file() or not os.access(args.worker_broker, os.X_OK):
                parser.error('--worker-broker must be an executable file')
            backend = ResidentBackend(args.worker_broker, args.config)
            stack.callback(backend.close)
        else:
            def backend(target, action):
                return run_device(target, action, args.config)
        server = stack.enter_context(ThreadingHTTPServer(('127.0.0.1', args.port), Handler))
        server.app = Application(token, backend)
        LOG.info('Listening on http://127.0.0.1:%s', args.port)
        server.serve_forever()


if __name__ == '__main__':
    main()
