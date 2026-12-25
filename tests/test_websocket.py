"""The real client against a local TLS WebSocket server that plays the part of a Steam CM."""

import ssl
import struct
import threading
import unittest
from unittest import mock

import gevent
import trustme
import vdf
from gevent import socket
from gevent.server import StreamServer
from gevent.ssl import SSLContext
from steam.core.msg import MsgProto
from steam.core.msg.unified import get_um
from steam.enums import EPersonaState, EResult
from steam.enums.emsg import EMsg
from steam.utils.proto import set_proto_bit
from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, BytesMessage, Request

from src.steam import achievements, auth, library, websocket
from src.steam.websocket import WebSocketConnection, client_context


class WebSocketLogonTests(unittest.TestCase):
    def test_logs_on_and_reports_games(self):
        outcome, received = {}, []

        def serve(sock, _address):
            tls = server_context.wrap_socket(sock, server_side=True)
            protocol = WSConnection(ConnectionType.SERVER)
            while True:
                data = tls.recv(65536)
                if not data:
                    return
                protocol.receive_data(data)
                for event in protocol.events():
                    if isinstance(event, Request):
                        tls.sendall(protocol.send(AcceptConnection()))
                    elif isinstance(event, BytesMessage):
                        emsg = EMsg(struct.unpack_from("<I", event.data)[0] & 0x7FFFFFFF)
                        received.append((emsg, bytes(event.data)))
                        if emsg == EMsg.ClientLogon:
                            reply = MsgProto(EMsg.ClientLogOnResponse)
                            reply.body.eresult = int(EResult.OK)
                            reply.body.heartbeat_seconds = 9
                            reply.header.steamid = 76561197960287930
                            tls.sendall(protocol.send(BytesMessage(data=reply.serialize())))
                        elif emsg == EMsg.ServiceMethodCallFromClient:
                            asked = MsgProto(emsg, bytes(event.data), parse=False)
                            name = asked.header.target_job_name
                            reply = MsgProto(EMsg.ServiceMethodResponse)
                            reply.header.target_job_name = name
                            reply.header.jobid_target = asked.header.jobid_source
                            reply.header.eresult = 1
                            reply.body = get_um(name, response=True)()
                            if name.startswith("Authentication."):
                                reply.body.access_token = "web-token"
                            else:
                                game = reply.body.games.add()
                                game.appid, game.playtime_forever = 440, 30
                            tls.sendall(protocol.send(BytesMessage(data=reply.serialize())))
                        elif emsg in (EMsg.ClientGetUserStats, EMsg.ClientStoreUserStats2):
                            asked = MsgProto(emsg, bytes(event.data))
                            get = emsg == EMsg.ClientGetUserStats
                            reply = MsgProto(EMsg.ClientGetUserStatsResponse if get
                                             else EMsg.ClientStoreUserStatsResponse)
                            reply.header.jobid_target = asked.header.jobid_source
                            reply.body.eresult = 1
                            if get:
                                reply.body.schema = vdf.binary_dumps(
                                    {"10": {"stats": {"1": {"bits": {"0": {"bit": 0}, "1": {"bit": 1}}}}}})
                                reply.body.crc_stats = 7
                            tls.sendall(protocol.send(BytesMessage(data=reply.serialize())))

        def work():
            server = StreamServer(("127.0.0.1", 0), serve)
            server.start()
            try:
                with mock.patch.object(auth, "fetch_servers",
                                       return_value=[("127.0.0.1", server.server_port)]), \
                        mock.patch.object(WebSocketConnection, "ssl_context", trusted):
                    client = auth.TokenSteamClient()
                    outcome["result"] = client.login_token("user", 76561197960287930, "refresh")
                    client.set_played_games(list(range(1, 41)), "My game")
                    client.change_status(persona_state=EPersonaState.Online)
                    client.sleep(0.3)
                    outcome["achievements"] = achievements.unlock(client, 76561197960287930, 10)
                    outcome["web"] = library.access_token(client, 76561197960287930, "refresh")
                    outcome["owned"] = library.owned_games(client, 76561197960287930)
                    outcome["logged_on"] = client.logged_on
                    client.disconnect()
            finally:
                server.stop()

        ca = trustme.CA()
        server_context = SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ca.issue_cert("127.0.0.1").configure_cert(server_context)
        trusted = client_context()
        ca.configure_trust(trusted)
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        thread.join(20)

        self.assertEqual(outcome, {"result": EResult.OK, "logged_on": True, "achievements": (1, 0, 1),
                                   "web": "web-token", "owned": {440: 30}})
        messages = dict(received)
        self.assertIn(EMsg.ClientLogon, messages)
        self.assertTrue(MsgProto(EMsg.ClientLogon, messages[EMsg.ClientLogon]).body.should_remember_password)
        status = MsgProto(EMsg.ClientChangeStatus, messages[EMsg.ClientChangeStatus])
        self.assertEqual(status.body.persona_state, EPersonaState.Online)
        played = MsgProto(EMsg.ClientGamesPlayed, messages[EMsg.ClientGamesPlayed])
        self.assertEqual(len(played.body.games_played), auth.MAX_GAMES)


class SilentServerTests(unittest.TestCase):
    def test_a_connection_that_stops_answering_is_dropped(self):
        outcome = {}

        def serve(sock, _address):
            tls = server_context.wrap_socket(sock, server_side=True)
            protocol = WSConnection(ConnectionType.SERVER)
            protocol.receive_data(tls.recv(65536))
            for event in protocol.events():
                if isinstance(event, Request):
                    tls.sendall(protocol.send(AcceptConnection()))
            while tls.recv(65536):  # reads, never answers
                pass

        def work():
            server = StreamServer(("127.0.0.1", 0), serve)
            server.start()
            try:
                with mock.patch.object(websocket, "IDLE_PING", 0.2), \
                        mock.patch.object(WebSocketConnection, "ssl_context", trusted):
                    connection = WebSocketConnection()
                    outcome["connected"] = connection.connect(("127.0.0.1", server.server_port))
                    gevent.sleep(1.0)
                    outcome["alive"] = connection.event_connected.is_set()
            finally:
                server.stop()

        ca = trustme.CA()
        server_context = SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ca.issue_cert("127.0.0.1").configure_cert(server_context)
        trusted = client_context()
        ca.configure_trust(trusted)
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        thread.join(20)

        self.assertEqual(outcome, {"connected": True, "alive": False})


if __name__ == "__main__":
    unittest.main()
