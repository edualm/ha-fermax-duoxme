"""Regression tests for the FCM receiver against a socket that hangs up (#7)."""

import importlib.util
import socket
import threading
import unittest
from unittest.mock import Mock

from tests.helpers import load_components

HAS_PUSH_RECEIVER = importlib.util.find_spec("push_receiver") is not None

CREDENTIALS = {"gcm": {"androidId": "1234", "securityToken": "5678"}}


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.push = self.enterContext(load_components()).push
        self.receiver = self.push._StoppablePushReceiver(
            CREDENTIALS, [], threading.Event(), Mock()
        )
        self.receiver.socket, self.peer = socket.socketpair()
        self.addCleanup(self.receiver.socket.close)
        self.addCleanup(self.peer.close)
        self.addCleanup(setattr, self.receiver, "socket", None)

    def test_read_joins_partial_chunks(self):
        self.peer.sendall(b"ab")
        self.peer.sendall(b"cd")
        self.assertEqual(self.receiver._PushReceiver__read(4), b"abcd")

    def test_empty_read_raises_instead_of_spinning(self):
        self.peer.sendall(b"a")
        self.peer.shutdown(socket.SHUT_WR)
        with self.assertRaises(ConnectionResetError):
            self.receiver._PushReceiver__read(2)


@unittest.skipUnless(HAS_PUSH_RECEIVER, "push_receiver library is not installed")
class RealReceiverHangupTests(unittest.TestCase):
    """Run the real library's listen() loop against a server that hangs up."""

    def setUp(self):
        self.push = self.enterContext(load_components(real_push_receiver=True)).push

    def test_server_hangup_reconnects_instead_of_spinning(self):
        stop = threading.Event()
        states = []

        def on_connection_change(connected):
            states.append(connected)
            if not connected:
                # The receiver noticed the hang-up and is reconnecting; stop
                # it there so the test does not open a real connection.
                stop.set()

        receiver = self.push._StoppablePushReceiver(
            CREDENTIALS, [], stop, on_connection_change
        )
        client, server = socket.socketpair()
        self.addCleanup(server.close)
        # Closing the client also ends the spinning loop if the fix regresses.
        self.addCleanup(client.close)
        receiver._PushReceiver__open = lambda: setattr(receiver, "socket", client)
        # Google hangs up: the client can still send its login, but every
        # read returns end-of-file.
        server.shutdown(socket.SHUT_WR)

        errors = []

        def listen():
            try:
                receiver.listen(Mock())
            except BaseException as err:  # noqa: BLE001 - checked below
                errors.append(err)

        thread = threading.Thread(target=listen, daemon=True)
        thread.start()
        thread.join(5)
        try:
            self.assertFalse(
                thread.is_alive(), "receiver is stuck reading a closed connection"
            )
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], self.push._ReceiverStopped)
            self.assertEqual(states[-1], False)
        finally:
            receiver.close()
