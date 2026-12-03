"""Run regressions with a temporary DB and external network transports disabled."""
import ipaddress
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / 'tests')]
    import requests
    import aiohttp
    original_connect = socket.socket.connect
    original_send = requests.Session.send
    original_async = aiohttp.ClientSession._request
    original_pair = socket.socketpair

    def local(host):
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return host == 'localhost'

    def pair(*args, **kwargs):
        # Windows asyncio uses a local TCP socket pair; this is not an API call.
        with patch.object(socket.socket, 'connect', original_connect):
            return original_pair(*args, **kwargs)

    def connect(sock, address):
        if isinstance(address, tuple) and local(address[0]):
            return original_connect(sock, address)
        raise requests.ConnectionError('External network forbidden in offline tests')

    def send(session, request, **kwargs):
        from urllib.parse import urlsplit
        if local(urlsplit(request.url).hostname or ''):
            return original_send(session, request, **kwargs)
        raise requests.ConnectionError('External HTTP forbidden in offline tests')

    async def async_request(session, method, url, **kwargs):
        from urllib.parse import urlsplit
        if local(urlsplit(str(url)).hostname or ''):
            return await original_async(session, method, url, **kwargs)
        raise aiohttp.ClientConnectionError('External HTTP forbidden in offline tests')

    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, APP_DB_FILE=str(Path(tmp) / 'offline.db'),
                                      ADMIN_PASSWORD='offline-test-only'))
        stack.enter_context(patch.object(socket.socket, 'connect', connect))
        stack.enter_context(patch.object(socket, 'socketpair', pair))
        stack.enter_context(patch.object(requests.Session, 'send', send))
        stack.enter_context(patch.object(aiohttp.ClientSession, '_request', async_request))
        try:
            from curl_cffi.requests import Session
            stack.enter_context(patch.object(Session, 'request', side_effect=requests.ConnectionError('Native HTTP forbidden in offline tests')))
        except ImportError:
            pass
        suite = unittest.defaultTestLoader.discover(str(root / 'tests'))
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    raise SystemExit(main())
