"""Check fragmented messages through the same socket and callbacks used in production."""

import unittest
from types import SimpleNamespace
from typing import Any, List, Tuple
from unittest.mock import Mock, patch

import octowebsocket

from octoeverywhere.interfaces import WebSocketOpCode
from octoeverywhere.websocketimpl import Client


class FrameAssembler:
    """Match the library's assembled payload and last-fragment opcode."""

    fire_cont_frame = False

    def extract(self, frame:Any) -> Tuple[int, Any]:
        return frame.firstOpcode, frame


class WebsocketReassemblyTests(unittest.TestCase):
    """Use real client callbacks even when discovery installs dependency stubs."""

    def test_assembler_preserves_opcode_without_rewrapping(self) -> None:
        """Only assembled continuations should receive the initial opcode."""
        assembler = FrameAssembler()
        sock = SimpleNamespace(cont_frame=assembler)
        Client._PreserveFragmentOpcode(sock) #pylint: disable=protected-access
        extract = assembler.extract
        Client._PreserveFragmentOpcode(sock) #pylint: disable=protected-access
        self.assertIs(assembler.extract, extract)
        for opcode in (WebSocketOpCode.TEXT, WebSocketOpCode.BINARY):
            frame = SimpleNamespace(firstOpcode=opcode.value, opcode=WebSocketOpCode.CONT.value)
            _, received = assembler.extract(frame)
            self.assertEqual(received.opcode, opcode.value)

    def test_open_callback_survives_missing_or_incompatible_assembler(self) -> None:
        """Some supported adapters do not expose the optional assembly hook."""
        opened = Mock()
        with patch("octoeverywhere.websocketimpl.WebSocketApp") as app:
            client = Client("ws://unused.invalid", onWsOpen=opened)
            onOpen = app.call_args[1]["on_open"]
            onOpen(SimpleNamespace())
            onOpen(SimpleNamespace(sock=SimpleNamespace(cont_frame=SimpleNamespace(fire_cont_frame=False))))
            self.assertEqual(opened.call_count, 2)
            client.Close()

    @unittest.skipUnless(hasattr(octowebsocket, "WebSocket"), "Discovery installed a socket stub. Run this module directly for native frames.")
    def test_final_continuation_keeps_text_or_binary_opcode(self) -> None:
        """Exercise the real library with an interleaved ping and a following single frame."""
        for opcode in (WebSocketOpCode.TEXT, WebSocketOpCode.BINARY):
            delivered:List[Tuple[WebSocketOpCode, bytes]] = []
            client = Client("ws://unused.invalid", onWsData=lambda _, data, kind, target=delivered: target.append((kind, bytes(data.Get()))))
            app:Any = client.Ws
            self.assertIsNotNone(app)
            assert app is not None
            sock:Any = octowebsocket.WebSocket(skip_utf8_validation=True)
            app.sock = sock
            app.on_open(app)
            frame:Any = octowebsocket.ABNF
            sock.recv_frame = Mock(side_effect=[
                frame(fin=0, opcode=opcode.value, data=bytearray(b"one")),
                frame(fin=1, opcode=frame.OPCODE_PING, data=bytearray(b"")),
                frame(fin=1, opcode=frame.OPCODE_CONT, data=bytearray(b"two")),
                frame(fin=1, opcode=frame.OPCODE_BINARY, data=bytearray(b"three")),
            ])
            sock.pong = Mock()
            self.assertEqual(sock.recv_data_frame(True)[0], frame.OPCODE_PING)
            for _ in range(2):
                _, received = sock.recv_data_frame(True)
                app.on_data(app, received.data, received.opcode, True)
            self.assertEqual(delivered, [(opcode, b"onetwo"), (WebSocketOpCode.BINARY, b"three")])
            app.sock = None
            client.Close()

    def test_thread_limit_does_not_strand_error_callback(self) -> None:
        """Close and notify the caller when a callback thread cannot start."""
        callback = Mock()
        client = Client("ws://unused.invalid", onWsError=callback)
        error = ConnectionError()
        with patch("threading.Thread.start", side_effect=RuntimeError("can't start new thread")), \
                patch("octoeverywhere.websocketimpl.Sentry.OnException"):
            client.handleWsError(error)
        callback.assert_called_once_with(client, error)
        self.assertFalse(client.hasPendingErrorCallbackFire)
        self.assertTrue(client.isClosed)
