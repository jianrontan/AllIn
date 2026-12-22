"""Production parser framing and threaded-worker compatibility after upgrades."""
import json
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

pytest.importorskip('fcntl')                    # gunicorn is POSIX-only; Windows serves waitress
from gunicorn.config import Config
from gunicorn.http import RequestParser
from gunicorn.http.errors import ParseException


def parse(encoding):
    wire = (b'POST / HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: ' +
            encoding + b'\r\n\r\n0\r\n\r\n')
    return next(RequestParser(Config(), iter([wire]), ('127.0.0.1', 1234)))


@pytest.mark.parametrize('suffix', [b'\x0b', b'\x0c'])
def test_transfer_encoding_rejects_non_http_whitespace(suffix):
    with pytest.raises(ParseException):
        parse(b'chunked' + suffix)


def test_transfer_encoding_allows_http_optional_whitespace():
    assert type(parse(b' \tchunked\t ').body.reader).__name__ == 'ChunkedReader'


def test_gthread_worker_serves_requests_and_stops_cleanly(tmp_path):
    (tmp_path/'review_wsgi.py').write_text(
        'def app(environ, start_response):\n'
        '    start_response("200 OK", [("Content-Type", "application/json")])\n'
        '    return [b\'{"status":"ok"}\']\n')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    command = [sys.executable, '-m', 'gunicorn', '--bind', f'127.0.0.1:{port}',
               '--workers', '1', '--threads', '2', '--timeout', '10',
               '--graceful-timeout', '2', '--error-logfile', '-', 'review_wsgi:app']
    process = subprocess.Popen(command, cwd=tmp_path, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}', timeout=1) as response:
                    assert json.loads(response.read()) == {'status': 'ok'}
                break
            except OSError:
                if process.poll() is not None or time.monotonic() >= deadline:
                    pytest.fail(f'gunicorn did not start: {process.poll()}')
                time.sleep(.05)
    finally:
        process.terminate()
        output, _ = process.communicate(timeout=10)
    assert process.returncode == 0, output
    assert 'gthread' in output
