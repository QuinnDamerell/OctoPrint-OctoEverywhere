"""Exercise the wrapper with real send workers, including release of the last client reference."""

import gc
import logging
import socket
import threading
import unittest
import weakref
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Tuple
from unittest.mock import Mock, patch

import octowebsocket

from octoeverywhere.buffer import Buffer
from octoeverywhere.websocketimpl import Client


class ObservedClient(Client):
    """Signal the end of the real queue worker without retaining its thread."""

    def __init__(self, **kwargs:Any) -> None:
        super().__init__("ws://unused.invalid", **kwargs)
        self.senderExited = threading.Event()
        self.senderThread:threading.Thread

    def _SendQueueThread(self) -> None:
        self.senderThread = threading.current_thread()
        try:
            super()._SendQueueThread()
        finally:
            self.senderExited.set()


class WebsocketLifecycleTests(unittest.TestCase):
    """Bound all waits so a failed lifecycle transition cannot hang the test runner."""

    def setUp(self) -> None:
        self.failures:List[Exception] = []

    def _start(self, action:Callable[[], None]) -> threading.Thread:
        def run() -> None:
            try:
                action()
            except Exception as exc:
                self.failures.append(exc)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def _join(self, *threads:threading.Thread) -> None:
        for thread in threads:
            thread.join(3)
            self.assertFalse(thread.is_alive(), thread.name)
        if self.failures:
            raise self.failures[0]

    def _mockClient(self, **kwargs:Any) -> Tuple[ObservedClient, Any, Dict[str, Any]]:
        with patch("octoeverywhere.websocketimpl.WebSocketApp") as factory:
            client = ObservedClient(**kwargs)
        return client, factory.return_value, factory.call_args[1]

    @unittest.skipUnless(hasattr(octowebsocket, "WebSocket"), "Run directly with the real WebSocket dependency")
    def test_clean_peer_close_releases_worker_and_client(self) -> None:
        """A normal peer close must suffice even when the caller never calls Close()."""
        events:List[str] = []
        client = ObservedClient(onWsOpen=lambda _: events.append("open"),
                                onWsClose=lambda _: events.append("close"),
                                onWsError=lambda _, err: events.append(str(err)))
        app:Any = client.Ws
        local, peer = socket.socketpair()
        with local, peer, patch("octowebsocket._core.handshake", return_value=SimpleNamespace(status=101)):
            local.settimeout(2)
            peer.settimeout(2)
            app.prepared_socket = local
            runner = self._start(client.RunUntilClosed)
            peer.sendall(b"\x88\x02\x03\xe8")
            self.assertEqual(peer.recv(1), b"\x88")
            self._join(runner)
            self.assertEqual(events, ["open", "close"])
            self.assertTrue(client.senderExited.wait(2))
            self._join(client.senderThread)
            self.assertTrue(client.isClosed)
            self.assertIsNone(client.Ws)
        ref = weakref.ref(client)
        del client
        gc.collect()
        self.assertIsNone(ref())

    def test_cancel_before_run_is_terminal(self) -> None:
        """A queued run is harmless after Close, even when invoked twice."""
        closed = Mock()
        client, app, _ = self._mockClient(onWsClose=closed)
        client.Send(Buffer(b"queued"))
        client.Close()
        client.RunUntilClosed()
        client.RunUntilClosed()
        app.run_forever.assert_not_called()
        closed.assert_called_once_with(client)
        self.assertEqual(client.SendQueueDataSizeBytes, 0)

    def test_cancel_during_start_ignores_late_open_and_data(self) -> None:
        """Older libraries may still call on_open after the wrapper is closed."""
        entered, resume = threading.Event(), threading.Event()
        opened, message, error, closed = Mock(), Mock(), Mock(), Mock()
        client, app, callbacks = self._mockClient(onWsOpen=opened, onWsData=message, onWsError=error, onWsClose=closed)
        def run(**_kwargs:Any) -> None:
            entered.set()
            if not resume.wait(3):
                raise TimeoutError("start gate")
            callbacks["on_open"](app)
            callbacks["on_data"](app, b"late", 2, True)
            callbacks["on_error"](app, ConnectionError())
            callbacks["on_close"](app, None, None)
        app.run_forever.side_effect = run
        runner = self._start(client.RunUntilClosed)
        try:
            self.assertTrue(entered.wait(2))
            client.Close()
            self.assertTrue(app.cancel_event.is_set())
        finally:
            resume.set()
        self._join(runner)
        opened.assert_not_called()
        message.assert_not_called()
        error.assert_not_called()
        closed.assert_called_once_with(client)
        # The second close targets the late socket opened by a legacy library.
        self.assertEqual(app.close.call_count, 2)
        self.assertTrue(client.senderExited.wait(2))

    def test_close_wakes_blocked_producer_before_socket_close_finishes(self) -> None:
        """Cancel the in-flight writer, queued data and producer without waiting for I/O."""
        sending, waiting, closing, release = (threading.Event() for _ in range(4))
        client, app, _ = self._mockClient()
        client.c_MaxSendQueueSizeBytes = 2
        app.run_forever.side_effect = lambda **_kwargs: release.wait(6)
        app.send.side_effect = lambda *_args: (sending.set(), release.wait(6))
        app.close.side_effect = lambda: (closing.set(), release.wait(6))
        runner = self._start(client.RunUntilClosed)
        try:
            data = bytearray(b"prefix12")
            client.Send(Buffer(data), msgStartOffsetBytes=6, msgSize=2)
            self.assertTrue(sending.wait(2))
            queued = Buffer(b"34")
            queuedRef = weakref.ref(queued)
            client.Send(queued)
            del queued
            with patch.object(logging.getLogger("octoeverywhere.websocketimpl"), "warning", side_effect=lambda *_args: waiting.set()):
                producer = self._start(lambda: client.Send(Buffer(b"56")))
                self.assertTrue(waiting.wait(2))
                closer = self._start(client.Close)
                self.assertTrue(closing.wait(2))
                self._join(producer)
            self.assertEqual(client.SendQueueDataSizeBytes, 0)
            self.assertIsNone(queuedRef())
            app.send.assert_called_once_with(data, 2, False, 6, 2)
        finally:
            release.set()
        self._join(closer, runner)
        self.assertTrue(client.senderExited.wait(2))
        app.close.assert_called_once()

    def test_sender_wakes_producer_when_space_returns(self) -> None:
        """The first in-flight buffer counts until sent, then producers run again."""
        sending, waiting, release, done = (threading.Event() for _ in range(4))
        client, app, _ = self._mockClient()
        client.c_MaxSendQueueSizeBytes = 1
        app.run_forever.side_effect = lambda **_kwargs: done.wait(6)
        def send(*_args:Any) -> None:
            if not sending.is_set():
                sending.set()
                release.wait(6)
            else:
                done.set()
        app.send.side_effect = send
        runner = self._start(client.RunUntilClosed)
        try:
            data = bytearray(b"prefix12")
            client.Send(Buffer(data), msgStartOffsetBytes=6)
            self.assertTrue(sending.wait(2))
            self.assertEqual(client.SendQueueDataSizeBytes, 2)
            app.send.assert_called_once_with(data, 2, False, 6, 2)
            with patch.object(logging.getLogger("octoeverywhere.websocketimpl"), "warning", side_effect=lambda *_args: waiting.set()):
                producer = self._start(lambda: client.Send(Buffer(b"next")))
                self.assertTrue(waiting.wait(2))
                self.assertTrue(producer.is_alive())
            release.set()
            self.assertTrue(done.wait(2))
            self._join(producer, runner)
            self.assertTrue(client.senderExited.wait(2))
            self.assertEqual(client.SendQueueDataSizeBytes, 0)
        finally:
            release.set()
            done.set()

    def test_close_waits_for_error_callback_once_without_holding_locks(self) -> None:
        """Repeated notifications and reentrant close must preserve error-before-close."""
        events:List[str] = []
        entered, resume, done = threading.Event(), threading.Event(), threading.Event()
        def error(_client:Any, _exception:Exception) -> None:
            entered.set()
            if resume.wait(3):
                events.append("error")
        def closed(owner:Any) -> None:
            events.append("close")
            owner.Close()
            done.set()
        client, app, callbacks = self._mockClient(onWsError=error, onWsClose=closed)
        def run(**_kwargs:Any) -> None:
            callbacks["on_error"](app, ConnectionError())
            callbacks["on_error"](app, ConnectionError())
            callbacks["on_close"](app, None, None)
        app.run_forever.side_effect = run
        runner = self._start(client.RunUntilClosed)
        try:
            self.assertTrue(entered.wait(2))
            self._join(runner)
            self.assertEqual(events, [])
        finally:
            resume.set()
        self.assertTrue(done.wait(2))
        callbacks["on_close"](app, None, None)
        self.assertEqual(events, ["error", "close"])
        self.assertTrue(client.senderExited.wait(2))

    def test_sender_start_failure_releases_queue_and_notifies_in_order(self) -> None:
        """Failure starting the sender must clean up even if run_forever never starts."""
        done = threading.Event()
        events:List[str] = []
        def closed(_client:Any) -> None:
            events.append("close")
            done.set()
        client, app, _ = self._mockClient(onWsError=lambda _, err: events.append(str(err)), onWsClose=closed)
        client.Send(Buffer(b"queued"))
        start = threading.Thread.start
        def failFirstThread(thread:threading.Thread) -> None:
            if not client.hasPendingErrorCallbackFire:
                raise RuntimeError("thread limit")
            start(thread)
        with patch("threading.Thread.start", new=failFirstThread):
            client.RunUntilClosed()
        self.assertTrue(done.wait(2))
        self.assertEqual(events, ["thread limit", "close"])
        self.assertTrue(client.isClosed)
        self.assertEqual(client.SendQueueDataSizeBytes, 0)
        app.run_forever.assert_not_called()

    def test_async_start_failure_cleans_up_without_invoking_callbacks_inline(self) -> None:
        """RunAsync callers can hold locks that the connection callbacks also need."""
        error = Mock()
        client, app, _ = self._mockClient(onWsError=error)
        client.Send(Buffer(b"queued"))
        with patch("threading.Thread.start", side_effect=RuntimeError("thread limit")), self.assertRaises(RuntimeError):
            client.RunAsync()
        self.assertTrue(client.isClosed)
        self.assertEqual(client.SendQueueDataSizeBytes, 0)
        self.assertIsNone(client.Ws)
        app.close.assert_called_once()
        error.assert_not_called()
