"""WebSocket transport for Steam CM servers.

``steam`` 1.4.4 only speaks raw TCP, which Steam now answers with ``ServiceUnavailable``.
Built on gevent's own socket/ssl, so nothing is monkeypatched and asyncio stays untouched.
"""

import logging
import random
import ssl
from typing import List, Tuple

import gevent
import requests
from gevent import socket
from gevent.ssl import SSLContext
from steam.core.connection import Connection
from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, BytesMessage, CloseConnection, Ping, RejectConnection, Request
from wsproto.utilities import ProtocolError

logger = logging.getLogger(__name__)

DIRECTORY_URL = "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v1/"
CONNECT_TIMEOUT = 15
IDLE_PING = 30.0  # seconds of silence before a ping; as many more without an answer drop the link


def client_context() -> SSLContext:
    """A verifying context whose sockets cooperate with gevent.

    ``gevent.ssl.create_default_context`` is the stdlib one and would block the whole thread.
    """
    context = SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # checks the certificate and the host name
    context.load_default_certs()
    return context


def fetch_servers(limit: int = 5) -> List[Tuple[str, int]]:
    """Up to ``limit`` lightly loaded WebSocket CM servers; empty when the directory is unreachable."""
    try:
        response = requests.get(DIRECTORY_URL, params={"cmtype": "websockets", "realm": "steamglobal"}, timeout=10)
        response.raise_for_status()
        entries = [e for e in response.json()["response"]["serverlist"] if e.get("type") == "websockets"]
        entries.sort(key=lambda e: e.get("wtd_load", 0))
        servers = []
        for entry in entries[:limit * 4]:
            host, _, port = entry["endpoint"].partition(":")
            servers.append((host, int(port or 443)))
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
        logger.warning("Could not get the Steam server list")
        return []
    return random.sample(servers, min(limit, len(servers)))


class WebSocketConnection(Connection):
    """One Steam message per binary WebSocket frame; TLS replaces Steam's channel encryption."""

    ssl_context = None  # tests replace it to trust their own certificate
    _protocol = None

    def connect(self, server_addr) -> bool:
        host, port = server_addr
        sock = None
        try:
            with gevent.Timeout(CONNECT_TIMEOUT, socket.timeout):
                context = self.ssl_context or client_context()
                sock = context.wrap_socket(socket.create_connection((host, port)), server_hostname=host)
                self._protocol = WSConnection(ConnectionType.CLIENT)
                sock.sendall(self._protocol.send(Request(host="{0}:{1}".format(host, port), target="/cmsocket/")))
                self._handshake(sock)
        except (OSError, ssl.SSLError, ProtocolError):
            if sock is not None:
                sock.close()
            return False

        self.socket = sock
        self.server_addr = server_addr
        self.recv_queue.queue.clear()
        self.event_connected.set()
        self._reader = gevent.spawn(self._reader_loop)
        self._writer = gevent.spawn(self._writer_loop)
        return True

    def _handshake(self, sock) -> None:
        while True:
            data = sock.recv(4096)
            if not data:
                raise OSError("closed during handshake")
            self._protocol.receive_data(data)
            for event in self._protocol.events():
                if isinstance(event, AcceptConnection):
                    return
                if isinstance(event, (RejectConnection, CloseConnection)):
                    raise OSError("WebSocket rejected")

    def put_message(self, message) -> None:
        self.send_queue.put(BytesMessage(data=message))

    def _writer_loop(self) -> None:
        while True:
            event = self.send_queue.get()
            try:
                self.socket.sendall(self._protocol.send(event))
            except (OSError, ssl.SSLError, ProtocolError):
                break
        self._drop()

    def _reader_loop(self) -> None:
        buffer = bytearray()
        pinged = False
        try:
            while True:
                # recv directly: select() cannot see bytes already buffered inside TLS.
                data = None
                with gevent.Timeout(IDLE_PING, False):
                    data = self.socket.recv(16384)
                if data is None:
                    if pinged:
                        raise OSError("Steam stopped answering")
                    pinged = True
                    self.send_queue.put(Ping())
                    continue
                if not data:
                    break
                pinged = False
                self._protocol.receive_data(data)
                for event in self._protocol.events():
                    if isinstance(event, BytesMessage):
                        buffer.extend(event.data)
                        if event.message_finished:
                            self.recv_queue.put(bytes(buffer))
                            buffer.clear()
                    elif isinstance(event, Ping):
                        self.send_queue.put(event.response())
                    elif isinstance(event, CloseConnection):
                        raise OSError("closed by Steam")
        except (OSError, ssl.SSLError, ProtocolError):
            pass
        self._drop()

    def _drop(self) -> None:
        # disconnect() kills the reader and writer, so it must not run inside one of them.
        gevent.spawn(self.disconnect)
