"""Web 服务边界测试。"""
import multiprocessing
import socket
import time
import unittest
from urllib.error import URLError
from urllib.request import urlopen

from flask import Flask

from web.app import run_web_server


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class WebServerTests(unittest.TestCase):
    def test_http_requests_are_served_by_waitress(self):
        """公开服务若退回 Flask 开发服务器，此测试应失败。"""
        app = Flask(__name__)

        @app.route('/probe')
        def probe():
            return 'ok'

        port = _free_port()
        context = multiprocessing.get_context('fork')
        process = context.Process(
            target=run_web_server,
            args=(app, '127.0.0.1', port),
            daemon=True,
        )
        process.start()
        try:
            deadline = time.time() + 10
            while True:
                try:
                    with urlopen(f'http://127.0.0.1:{port}/probe', timeout=1) as response:
                        body = response.read().decode()
                        server = response.headers.get('Server', '')
                    break
                except (URLError, ConnectionError, OSError):
                    if not process.is_alive():
                        self.fail('Web server exited before accepting requests')
                    if time.time() >= deadline:
                        self.fail('Web server did not accept requests within 10 seconds')
                    time.sleep(0.05)

            self.assertEqual(body, 'ok')
            self.assertTrue(
                server.lower().startswith('waitress'),
                f'Expected Waitress, got Server header: {server!r}',
            )
        finally:
            process.terminate()
            process.join(5)
            if process.is_alive():
                process.kill()
                process.join(5)


if __name__ == '__main__':
    unittest.main()
