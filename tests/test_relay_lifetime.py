"""HTTP relay regressions that exercise stream ownership and failure isolation."""

# pylint: disable=import-error,no-name-in-module,protected-access
# pyright: reportUnknownMemberType=false

import contextlib
import errno
import logging
import os
import threading
import time
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Set, cast
from unittest.mock import MagicMock, Mock, patch

import requests
import urllib3

from octoeverywhere.buffer import Buffer
from octoeverywhere.compression import Compression, CompressionError
from octoeverywhere.httpresult import HttpResult
from octoeverywhere.httpsessions import HttpSessions
from octoeverywhere.httpstreamaccumulationreader import HttpStreamAccumulationReader
from octoeverywhere.octohttprequest import OctoHttpRequest
from octoeverywhere.localip import LocalIpHelper
from octoeverywhere.Proto import HttpInitialContext
from octoeverywhere.Proto.DataCompression import DataCompression
from octoeverywhere.Proto.PathTypes import PathTypes
from octoeverywhere.sentry import Sentry
from octoeverywhere.streamreadhelper import StreamReadHelper
from octoeverywhere.WebStream import octowebstreamhttphelper as relay
from octoeverywhere.WebStream.octoheaderimpl import HeaderHelper, InvalidAbsoluteUrlError
from octoeverywhere.WebStream.uploadbody import UploadBody
from octoeverywhere.WebStream.octowebstreamhttphelper import MsgBuilderContext, OctoWebStreamHttpHelper
from octoeverywhere.WebStream.octowebstreamwshelper import OctoWebStreamWsHelper


def Context(path:str, pathType:int=PathTypes.Relative) -> Mock:
    context = Mock()
    context.Path.return_value = path.encode()
    context.PathType.return_value = pathType
    context.HeadersLength.return_value = 0
    context.Method.return_value = b"GET"
    context.OctoHost.return_value = b"fixture.example"
    return context


def OpenMessage(context:Mock) -> Mock:
    message = Mock()
    message.FullStreamDataSize.return_value = 0
    message.HttpInitialContext.return_value = context
    message.MsgPriority.return_value = 10
    message.IsOpenMsg.return_value = True
    message.IsControlFlagsOnly.return_value = False
    message.IsWebsocketStream.return_value = False
    message.DataLength.return_value = 0
    message.IsDataTransmissionDone.return_value = True
    return message


class OlderRawResponse:
    """A urllib3 response without the methods that the older versions we support don't have."""

    def __init__(self, raw:Any) -> None:
        self.raw = raw

    def __getattr__(self, name:str) -> Any:
        if name in ("read1", "shutdown"):
            raise AttributeError(name)
        return getattr(self.raw, name)


class RelayLifetimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = logging.getLogger("relay-lifetime")
        self.finishOrigin = threading.Event()
        self.originConnections:Set[Any] = set()
        self.session = requests.Session()
        self.addCleanup(self.session.close)
        self.stream = Mock()
        self.helper = self._createHelper()
        commands = Mock()
        commands.IsCommandRequest.return_value = False
        self._patch(relay.CommandHandler, "Get", commands)
        self._patch(relay.Compat, "GetWebRequestResponseHandler", None)
        webcam = Mock()
        webcam.IsSnapshotOrWebcamStreamOracleRequest.return_value = False
        self._patch(relay.WebcamHelper, "Get", webcam)
        self._patch(relay.Compat, "GetSlipstream", None)
        self._patch(relay.Compat, "GetLocalAuth", None)
        self._patch(relay.Compat, "GetRelayWebcamStreamDetector", None)
        self._patch(relay.Compat, "GetRelayWebsocketProvider", None)

    def _createHelper(self) -> OctoWebStreamHttpHelper:
        helper = OctoWebStreamHttpHelper(1, self.logger, self.stream, OpenMessage(Context("/")), 0)
        self.addCleanup(helper.UploadBody.Cleanup)
        self.addCleanup(helper.CompressionContext.__exit__, None, None, None)
        return helper

    def _patch(self, obj:Any, name:str, value:Any) -> None:
        replacement = patch.object(obj, name, return_value=value)
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_absolute_authority(self) -> None:
        for url, host in [
            ("http://a/x?next=http://b/foo", "a"), ("https://ab?next=/foo", "ab"),
            ("http://camera:8080/", "camera:8080"), ("https://a:4430", "a:4430"),
            ("https://a:80", "a:80"), ("http://a:443", "a:443"),
            ("https://user:password@camera:443/x", "camera"),
            ("http://[fd00::80]:8080/", "[fd00::80]:8080"), ("http://[::1]:80", "[::1]"),
        ]:
            with self.subTest(url=url):
                self.assertEqual(HeaderHelper._HostHostAddress(self.logger, Context(url, PathTypes.Absolute)), host)
        for url in ["", "camera:8080/", "/no-scheme", "http://", "ftp://a", "http://a:65536",
                    "http://[::1]junk", "http://a:", "http://a:0", "http://a\r\nbad/", "http://bad host/"]:
            with self.subTest(url=url), self.assertRaises(InvalidAbsoluteUrlError):
                HeaderHelper._HostHostAddress(self.logger, Context(url, PathTypes.Absolute))

    def test_bad_target_closes_only_current_stream(self) -> None:
        self.helper.WebStreamOpenMsg = OpenMessage(Context("camera:8080/", PathTypes.Absolute))
        with patch.object(OctoHttpRequest, "MakeHttpCallOctoStreamHelper") as call:
            self.helper.executeHttpRequest()
        call.assert_not_called()
        self.stream.Close.assert_called_once()

    def test_ip_probe_failure_skips_unusable_http_and_websocket_fallbacks(self) -> None:
        with patch("octoeverywhere.localip.socket.socket", side_effect=OSError(errno.EMFILE, "full")):
            self.assertEqual(LocalIpHelper.TryToGetLocalIpOfThisDevice(), "")
        with patch("octoeverywhere.localip.socket.socket") as factory:
            probe = factory.return_value.__enter__.return_value
            probe.connect.side_effect = OSError(errno.ENETUNREACH, "no route")
            self.assertEqual(LocalIpHelper.TryToGetLocalIpOfThisDevice(), "")
            factory.return_value.__exit__.assert_called_once()
        with patch.object(LocalIpHelper, "TryToGetLocalIpOfConnectionTarget", return_value=""), \
             patch.object(OctoHttpRequest, "MakeHttpCallAttempt", return_value=OctoHttpRequest.AttemptResult(False, None)) as attempt:
            self.assertIsNone(OctoHttpRequest.MakeHttpCall(self.logger, "/api", PathTypes.Relative, "GET", {}))
            self.assertEqual(attempt.call_count, 2)
            websocket = OctoWebStreamWsHelper.__new__(OctoWebStreamWsHelper)
            websocket.HttpInitialContext = Context("/ws")
            for used in (2, 3):
                websocket.ConnectionAttempt = used
                self.assertIsNone(websocket._GetWebsocketObject())

    def test_replay_and_cleanup_of_cancelled_file_upload(self) -> None:
        data = b"replay"
        self.helper.UploadBody = UploadBody(self.logger, 1, len(data), self.helper.CompressionContext, maxInMemoryBodyBytes=1)
        body = self.helper.UploadBody
        self.addCleanup(body.Cleanup)
        msg = OpenMessage(Context("/"))
        msg.DataAsByteArray.return_value = bytearray(data)
        msg.DataLength.return_value = len(data)
        msg.DataCompression.return_value = DataCompression.None_
        body.AppendMessage(msg)
        body.Finalize()
        # Close on the shared websocket thread cannot discard the finalized
        # payload while the HTTP thread opens/retries a request.
        self.helper.Close()
        with body.OpenForRequest() as reader:
            assert reader is not None and not isinstance(reader, (bytes, bytearray, memoryview))
            self.assertEqual(reader.read(), data)
        with body.OpenForRequest() as reader:
            assert reader is not None and not isinstance(reader, (bytes, bytearray, memoryview))
            self.assertEqual(reader.read(), data)
            reader.seek(0)
            self.assertEqual(reader.read(), data)
        body.Cleanup()
        body.Cleanup()
        self.assertIsNone(body._bodyFilePath)

    def test_upload_open_failure_releases_the_registered_reader(self) -> None:
        body = UploadBody(self.logger, 1, 4, self.helper.CompressionContext, maxInMemoryBodyBytes=1)
        self.addCleanup(body.Cleanup)
        msg = OpenMessage(Context("/"))
        msg.DataAsByteArray.return_value = bytearray(b"data")
        msg.DataLength.return_value = 4
        msg.DataCompression.return_value = DataCompression.None_
        body.AppendMessage(msg)
        body.Finalize()
        with patch("builtins.open", side_effect=OSError(errno.EMFILE, "full")), patch.object(HttpSessions, "GetSession") as session:
            result = OctoHttpRequest.MakeHttpCallAttempt(self.logger, "upload", "POST", "http://cam/", {}, body, None, False, "http://fallback/")
        self.assertTrue(result.IsChainDone)
        assert result.Result is not None
        self.assertEqual(result.Result.StatusCode, 502)
        session.assert_not_called()
        body.Cleanup()
        self.assertEqual(body._activeReadContextCount, 0)
        self.assertIsNone(body._bodyFilePath)

    def test_retries_close_discarded_responses_only(self) -> None:
        def response(status:int) -> requests.Response:
            result = requests.Response()
            result.status_code = status
            result.raw = Mock()
            result.raw.headers = {}
            return result

        original, intermediate, retry, success = [response(status) for status in (404, 404, 431, 200)]
        with patch.object(HttpSessions, "GetSession") as session, \
             patch.object(LocalIpHelper, "TryToGetLocalIpOfConnectionTarget", return_value="127.0.0.1"):
            session.return_value.request.side_effect = [original, intermediate, retry, success]
            result = OctoHttpRequest.MakeHttpCall(self.logger, "/api", PathTypes.Relative, "GET", {})
        assert result is not None
        self.assertEqual(result.StatusCode, 200)
        for discarded in (original, intermediate, retry):
            cast(Mock, discarded.raw).close.assert_called_once()
        cast(Mock, success.raw).close.assert_not_called()
        result.Free()
        cast(Mock, success.raw).close.assert_called_once()

    def test_parallel_response_headers_have_independent_builders(self) -> None:
        def roundTrip(streamId:int) -> None:
            result = HttpResult(200, {}, "/", False)
            value = "stream=" + str(streamId)
            result.Headers.add("Set-Cookie", value)
            result.Headers.add("Set-Cookie", "second=" + value)
            context = MsgBuilderContext()
            context.CreateBuilder()
            builder = context.Builder
            assert builder is not None
            helper = OctoWebStreamHttpHelper.__new__(OctoWebStreamHttpHelper)
            vector = helper.buildHeaderVector(builder, result)
            assert vector is not None
            HttpInitialContext.Start(builder)
            HttpInitialContext.AddHeaders(builder, vector)
            builder.Finish(HttpInitialContext.End(builder))
            received = HttpInitialContext.HttpInitialContext.GetRootAs(builder.Output())
            self.assertEqual(received.HeadersLength(), 2)
            for i, expected in enumerate((value, "second=" + value)):
                header = received.Headers(i)
                assert header is not None
                self.assertEqual((header.Key(), header.Value()), (b"Set-Cookie", expected.encode()))

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(roundTrip, range(100)))

    def _startOrigin(self, path:str, contentType:str="text/plain", body:bytes=b"part", chunked:bool=True) -> HttpResult:
        finish = self.finishOrigin
        connections = self.originConnections = set()

        class Origin(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format:str, *args:object) -> None: #pylint: disable=redefined-builtin
                del format, args

            def do_GET(self) -> None:
                connections.add(self.client_address)
                self.send_response(200)
                self.send_header("Content-Type", contentType)
                if self.path in ("/first", "/next"):
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if self.path == "/next":
                        finish.wait(5)
                    self.wfile.write(body)
                    return
                self.send_header(*(("Transfer-Encoding", "chunked") if chunked else ("Connection", "close")))
                self.end_headers()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(body), body) if chunked else body)
                self.wfile.flush()
                if self.path == "/complete":
                    self.wfile.write(b"0\r\n\r\n")
                    return
                if self.path == "/blocked":
                    finish.wait(5)
                # Deliberately omit the terminating zero chunk.
                self.close_connection = True

        server = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(finish.set)
        url = f"http://127.0.0.1:{server.server_port}" + path
        return HttpResult.BuildFromRequestLibResponse(self.session.get(url, stream=True, timeout=5), url)

    def _relay(self, helper:OctoWebStreamHttpHelper, result:HttpResult) -> None:
        with patch.object(OctoHttpRequest, "MakeHttpCallOctoStreamHelper", return_value=result), \
             patch.object(helper, "shouldCompressBody", return_value=False):
            helper.executeHttpRequest()

    def test_cancel_after_pool_handoff_does_not_interrupt_the_next_request(self) -> None:
        # Pause urllib3 between publishing the socket and clearing the old
        # response's connection reference. The second request owns it now.
        for path in ("/first", "/complete"):
            with self.subTest(path=path):
                self._checkPoolHandoff(path)

    def _checkPoolHandoff(self, path:str) -> None:
        self.finishOrigin.clear()
        result = self._startOrigin(path)
        response = result.ResponseForBodyRead
        assert response is not None
        helper = self._createHelper()
        pool = response.raw._pool
        assert pool is not None
        putConnection = pool._put_conn
        returned, resume = threading.Event(), threading.Event()

        def pauseAfterReturn(connection:Any) -> None:
            putConnection(connection)
            if not returned.is_set():
                returned.set()
                resume.wait(5)

        with patch.object(pool, "_put_conn", pauseAfterReturn), ThreadPoolExecutor(2) as workers:
            request = workers.submit(self._relay, helper, result)
            try:
                self.assertTrue(returned.wait(3))
                with self.session.get(result.Url.rsplit("/", 1)[0]+"/next", stream=True, timeout=5) as other:
                    self.assertEqual(len(self.originConnections), 1)
                    self.assertIs(response.raw.connection, other.raw.connection)
                    workers.submit(helper.Close).result(timeout=2)
                    if path == "/complete":
                        # The consumer exiting interrupts the accumulation reader.
                        request.result(timeout=2)
                    self.finishOrigin.set()
                    self.assertEqual(other.content, b"part")
            finally:
                resume.set()
                self.finishOrigin.set()
            request.result(timeout=3)
            if helper.HttpStreamAccumulationReader is not None:
                helper.HttpStreamAccumulationReader.ReadThread.join(2)
                self.assertFalse(helper.HttpStreamAccumulationReader.ReadThread.is_alive())

    def test_cancel_before_pool_handoff_discards_interrupted_socket(self) -> None:
        with self._startOrigin("/first") as result:
            response = result.ResponseForBodyRead
            assert response is not None
            StreamReadHelper.PrepareForInterrupt(response.raw)
            # The last bytes may already be buffered when shutdown is called.
            with patch.object(StreamReadHelper, "_ShutdownRead") as shutdown:
                StreamReadHelper.InterruptRead(response.raw)
                self.assertEqual(response.raw.read(), b"part")
                StreamReadHelper.InterruptRead(response.raw)
                shutdown.assert_called_once()
            self.assertEqual(self.session.get(result.Url, timeout=5).content, b"part")
            self.assertEqual(len(self.originConnections), 2)

    def test_cancel_while_chunk_reader_is_blocked(self) -> None:
        with patch.object(Sentry, "OnException") as report:
            with self._startOrigin("/blocked") as result:
                reader = HttpStreamAccumulationReader(self.logger, 1, result, 0.01)
                data = reader.Read()
                assert data is not None
                self.assertEqual(data.GetBytesLike(), b"part")
                reader.CloseAsync()
                reader.CloseAsync()
                self.assertIsNone(reader.Read())
            # On Windows a pending select() may not notice shutdown until
            # the peer responds. Exiting the consumer must not wait for it.
            self.finishOrigin.set()
            reader.ReadThread.join(1)
            self.assertFalse(reader.ReadThread.is_alive())
            self.assertFalse(reader.ReadFailed)
            report.assert_not_called()

    def test_reader_is_the_only_response_owner_on_cancellation(self) -> None:
        entered = threading.Event()
        cancelled = threading.Event()
        response = MagicMock()

        def read(size:int) -> bytes:
            del size
            entered.set()
            cancelled.wait(2)
            raise AttributeError("Read interrupted")

        response.raw.read1.side_effect = read
        response.raw.shutdown.side_effect = cancelled.set
        with patch.object(Sentry, "OnException") as report:
            with HttpResult(200, {}, "/", False, requestLibResponseObj=response) as result:
                reader = HttpStreamAccumulationReader(self.logger, 1, result, 0.01)
                self.assertTrue(entered.wait(1))
                reader.CloseAsync()
                response.close.assert_not_called()
            reader.ReadThread.join(1)
            self.assertFalse(reader.ReadThread.is_alive())
            response.close.assert_called_once()
            report.assert_not_called()

    def test_truncated_chunk_is_not_reported_as_complete(self) -> None:
        # Webcam streams are read frame by frame on the stream thread, everything else here uses the reader thread.
        frame = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: 2000\r\n\r\n" + b"j" * 2000 + b"\r\n"
        for contentType, body in (("text/plain", b"part"), ("multipart/x-mixed-replace;boundary=frame", frame)):
            with self.subTest(contentType=contentType), patch.object(Sentry, "OnException") as report:
                self.stream.reset_mock()
                result = self._startOrigin("/truncated", contentType, body)
                with self.assertLogs(self.logger, "INFO") as logs:
                    self._relay(self._createHelper(), result)
                self.stream.Close.assert_called_once()
                for sent in self.stream.SendToOctoStream.call_args_list:
                    self.assertFalse(sent[0][3], "Sent a successful final response for a truncated stream")
                report.assert_not_called()
                self.assertIn(f"got:{len(body)} {result.Url}", logs.output[-1])

    def test_close_delimited_multipart_requires_the_declared_payload(self) -> None:
        # EOF can arrive with the header, during the first body read, or in a later bounded slice.
        header = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: 2000\r\n\r\n"
        for size in (0, 500, 1600, 1999):
            with self.subTest(size=size), patch.object(relay.MemoryManager, "OctoWebStreamHttpHelper_MaxMultipartReadSizeBytes", 1024):
                self.stream.reset_mock()
                result = self._startOrigin("/eof", "multipart/x-mixed-replace;boundary=frame", header + b"j" * size, chunked=False)
                self._relay(self._createHelper(), result)
                self.stream.Close.assert_called_once()
                for sent in self.stream.SendToOctoStream.call_args_list:
                    self.assertFalse(sent[0][3], "Sent a successful final response for a partial frame")

    def test_close_delimited_multipart_preserves_optional_trailing_crlf(self) -> None:
        for size, trailer in ((10, b""), (10, b"\r\n"), (2000, b""), (2000, b"\r\n")):
            frame = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % size + b"j" * size
            with self.subTest(size=size, trailer=trailer), patch.object(relay.MemoryManager, "OctoWebStreamHttpHelper_MaxMultipartReadSizeBytes", 1024):
                helper = self._createHelper()
                received = bytearray()
                with self._startOrigin("/eof", "multipart/x-mixed-replace;boundary=frame", frame + trailer, chunked=False) as result:
                    while True:
                        count = helper.readStreamChunk(result, "frame")
                        if count == 0:
                            break
                        assert helper.BodyReadTempBuffer is not None
                        received.extend(helper.BodyReadTempBuffer.GetBytesLike()[:count])
                self.assertEqual(received, frame + trailer)
                self.assertEqual(helper.MultipartReadsPerSecondCounter, 1)

    def test_server_sent_events_are_delivered_live(self) -> None:
        """An event stream can stay open for hours, so events must be sent as they arrive and not when it ends."""
        sent = threading.Event()
        self.stream.SendToOctoStream.side_effect = lambda *args: sent.set()
        result = self._startOrigin("/blocked", "text/event-stream", b"data: 1\n\n")
        with ThreadPoolExecutor(1) as pool:
            request = pool.submit(self._relay, self.helper, result)
            self.assertTrue(sent.wait(3))
            self.helper.Close()
            self.finishOrigin.set()
            request.result(timeout=3)

    def test_older_urllib3_reads_live_text_and_reuses_the_connection(self) -> None:
        """The Sonic Pad and PY 3.7 use a urllib3 without read1. A normal read would hold back small live text."""
        for path in ("/blocked", "/complete"):
            with self.subTest(path=path):
                result = self._startOrigin(path)
                response = result.ResponseForBodyRead
                assert response is not None
                response.raw = OlderRawResponse(response.raw)
                with result:
                    reader = HttpStreamAccumulationReader(self.logger, 1, result, 0.01)
                    data = reader.Read()
                    # The blocked server is still waiting here, so this must not wait for a full read size.
                    assert data is not None
                    self.assertEqual(data.GetBytesLike(), b"part")
                    self.finishOrigin.set()
                    self.assertIsNone(reader.Read())
                reader.ReadThread.join(3)
                self.assertEqual(reader.ReadFailed, path == "/blocked")
                if path == "/complete":
                    self.session.get(result.Url, timeout=5)
                    self.assertEqual(len(self.originConnections), 1, "The first request's connection wasn't reused")

    def test_interrupt_wakes_a_stalled_read(self) -> None:
        """A server that goes quiet must not hold a thread and socket until the read timeout."""
        for chunked in (True, False):
            for wrap in (lambda raw: raw, OlderRawResponse):
                with self.subTest(chunked=chunked, older=wrap is OlderRawResponse):
                    result = self._startOrigin("/blocked", chunked=chunked)
                    self.addCleanup(result.Free)
                    response = result.ResponseForBodyRead
                    assert response is not None
                    raw = wrap(response.raw)
                    StreamReadHelper.PrepareForInterrupt(raw)
                    self.assertEqual(raw.read(4), b"part")
                    StreamReadHelper.InterruptRead(raw)
                    if os.name == "nt":
                        # On Windows a read only notices the shutdown once the peer responds.
                        self.finishOrigin.set()
                    start = time.monotonic()
                    with contextlib.suppress(urllib3.exceptions.ProtocolError):
                        self.assertEqual(raw.read(1), b"")
                    self.assertLess(time.monotonic() - start, 3)

    def test_interrupt_never_throws(self) -> None:
        """The read can end at the same moment. If that error escaped, it would reset the entire session."""
        for error in (TypeError("'NoneType' object is not callable"), AttributeError(), ValueError(), RuntimeError(), OSError()):
            raw = Mock()
            raw.shutdown.side_effect = error
            StreamReadHelper.InterruptRead(raw)
            raw.shutdown.assert_called_once()
        StreamReadHelper.InterruptRead(None)

    def test_close_wakes_a_stalled_direct_read(self) -> None:
        """Webcam streams and known length downloads are read on the stream's own thread."""
        for headers in ({"Content-Type": "multipart/x-mixed-replace;boundary=frame"}, {"Content-Length": "1000"}):
            with self.subTest(headers=headers), patch.object(Sentry, "OnException") as report:
                entered, interrupted = threading.Event(), threading.Event()
                response = MagicMock()

                def read(target:memoryview, entered:threading.Event=entered, interrupted:threading.Event=interrupted) -> int:
                    entered.set()
                    self.assertTrue(interrupted.wait(5))
                    # For https, the raw encrypted bytes can be returned after the shutdown.
                    return len(target)

                response.raw.readinto.side_effect = read
                response.raw.shutdown.side_effect = interrupted.set
                helper = self._createHelper()
                with ThreadPoolExecutor(1) as pool:
                    request = pool.submit(self._relay, helper, HttpResult(200, headers, "/", False, requestLibResponseObj=response))
                    self.assertTrue(entered.wait(3))
                    helper.Close()
                    # Only the thread doing the read can close the response.
                    response.raw.close.assert_not_called()
                    request.result(timeout=3)
                response.raw.shutdown.assert_called_once()
                response.raw.readinto.assert_called_once()
                self.stream.SendToOctoStream.assert_not_called()
                report.assert_not_called()

    def test_corrupt_zlib_only_fails_its_own_stream(self) -> None:
        """Devices without zstd use zlib. Any other type of error resets the entire session."""
        with self.assertRaises(CompressionError):
            Compression.__new__(Compression).Decompress(self.helper.CompressionContext, Buffer(b"corrupt"), 10, True, DataCompression.Zlib)
        for data, size in ((b"corrupt", 10), (zlib.compress(b"short"), 10), (zlib.compress(b"too long"), 4)):
            with self.subTest(data=data):
                body = UploadBody(self.logger, 1, size, self.helper.CompressionContext)
                self.addCleanup(body.Cleanup)
                msg = OpenMessage(Context("/"))
                msg.DataAsByteArray.return_value = bytearray(data)
                msg.DataLength.return_value = len(data)
                msg.OriginalDataSize.return_value = size
                msg.DataCompression.return_value = DataCompression.Zlib
                body.AppendMessage(msg)
                with self.assertRaises(CompressionError):
                    body.Finalize()
