"""Client transport failures and redirect credential boundary, using fake tokens."""
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from iot_client import APIError, request


class ClientTests(unittest.TestCase):
    def test_truncated_response_is_a_sanitized_api_error(self):
        opener = Mock()
        opener.open.side_effect = IncompleteRead(b'fake-response')
        with patch('iot_client.read_token', return_value='a' * 64), \
                patch('iot_client.urllib.request.build_opener', return_value=opener):
            with self.assertRaisesRegex(APIError, '^api-unavailable$'):
                request('status', 'bedroom-light')

    def test_redirect_does_not_forward_bearer_token(self):
        paths = []
        class RedirectHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                self.send_response(302)
                self.send_header('Location', '/unexpected')
                self.send_header('Content-Length', '0')
                self.end_headers()

            def log_message(self, *args):
                pass  # antislop: ignore -- test HTTP handler suppresses request logs

        server = ThreadingHTTPServer(('127.0.0.1', 0), RedirectHandler)
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.01))
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as folder:
                token = Path(folder) / 'api.token'
                token.write_text('a' * 64)
                token.chmod(0o600)
                with self.assertRaisesRegex(APIError, '^api-error$'):
                    request('status', 'bedroom-light', token_path=token,
                            base_url=f'http://127.0.0.1:{server.server_port}')
            self.assertEqual(paths, ['/v1/devices/bedroom-light/state'])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)


if __name__ == '__main__':
    unittest.main()
