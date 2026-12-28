import base64
import logging
import threading
import time
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from octoeverywhere.buffer import Buffer, ByteLikeOrMemoryView
from octoeverywhere.compression import Compression, CompressionContext, CompressionError
from octoeverywhere.Proto import OctoStreamMessage, WebStreamMsg
from octoeverywhere.sentry import Sentry
from octoeverywhere.WebStream.octowebstream import OctoWebStream
from octoeverywhere.Proto.DataCompression import DataCompression
from octoeverywhere.zstandarddictionary import ZStandardDictionary

try:
    import zstandard as zstd
except ImportError:
    zstd = None


# Frozen with python-zstandard 0.22.0 (libzstd 1.5.5), using the existing
# dictionary ID 1 and level 3. Keep these bytes fixed when upgrading the codec:
# same-version round trips alone cannot detect breaking older peers.
# Streaming chunks were captured after FLUSH_BLOCK, before ending the frame,
# matching the relay's per-message flush and exact uncompressed-size contract.
LEGACY_SINGLE = base64.b64decode(
    "KLUv/WEBAAiFAQBDAQQqWi1sO81/YhyGUX23+nUCCPy1WJgHpRj5zcGmxtgyaWPWn0/aaL0JFle2xAc="
)
# ZstdNet 1.5.7 Compressor.Wrap(PAYLOADS[0]), matching the service's
# CompressionPool.RentZstdCompressor single-message path without a dictionary.
SERVER_SINGLE = base64.b64decode(
    "KLUv/WAACGUCAOQDeyJzdGF0dXMiOmUiOiJwcmludGluZyIsInByb2dyZXNzIjowLjI1LCJmaWxl"
    "bmFtdGVzdC5nY29kZSJ9fQoDALVYgisnxV6xggQ="
)
LEGACY_STREAM = tuple(base64.b64decode(value) for value in (
    "KLUv/QFYAYQBAEMBBCpaLWw7zX9iHIZRfbf6dQII/LVYmAelGPnNwabG2DJpY9afT9povQkWV7bEBw==",
    "bAAAGHs1MALM0AD5+wH8Cw==",
    "VAgABBAAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyAhIiMkJSYnKCkqKywtLi8wMTIz"
    "NDU2Nzg5Ojs8PT4/QEFCQ0RFRkdISUpLTE1OT1BRUlNUVVZXWFlaW1xdXl9gYWJjZGVmZ2hpamts"
    "bW5vcHFyc3R1dnd4eXp7fH1+f4CBgoOEhYaHiImKi4yNjo+QkZKTlJWWl5iZmpucnZ6foKGio6Sl"
    "pqeoqaqrrK2ur7CxsrO0tba3uLm6u7y9vr/AwcLDxMXGx8jJysvMzc7P0NHS09TV1tfY2drb3N3e"
    "3+Dh4uPk5ebn6Onq6+zt7u/w8fLz9PX29/j5+vv8/f7/AQAA/QPqmgI=",
))
PAYLOADS = (
    b'{"status":{"state":"printing","progress":0.25,"filename":"test.gcode"}}\n' * 32,
    b'{"status":{"state":"printing","progress":0.50,"filename":"test.gcode"}}\n' * 32,
    bytes(range(256)) * 3,
)


class TestZlibCompatibility(unittest.TestCase):
    def setUp(self) -> None:
        # The zlib fallback requires neither the optional zstd package nor its installer.
        self.compression = Compression.__new__(Compression)
        self.context = CompressionContext(logging.getLogger("test-zlib"))
        self.addCleanup(self.context.__exit__, None, None, None)

    def _decode(self, payload:bytes, size:int) -> bytes:
        result = self.compression.Decompress(self.context, Buffer(payload), size, False, DataCompression.Zlib)
        return result.ForceAsBytes()

    def test_websocket_messages_are_independent_and_can_be_empty(self) -> None:
        for data in (b"", *PAYLOADS):
            self.assertEqual(self._decode(zlib.compress(data), len(data)), data)

    def test_websocket_rejects_bad_length_incomplete_and_trailing_data(self) -> None:
        chunk = zlib.compress(b"hello")
        # Removing only a checksum byte still produces all five uncompressed bytes.
        for data, size in ((chunk, 3), (chunk, 8), (chunk, 0), (chunk, -1), (chunk, 2**64 - 1),
                           (chunk[:-1], 5), (chunk + b"junk", 5), (chunk + chunk, 5), (b"", 0), (b"bad", 5)):
            with self.subTest(payload=data, size=size), self.assertRaises(CompressionError):
                self._decode(data, size)

    def test_websocket_limits_inflation_even_when_declared_size_is_zero(self) -> None:
        chunk = zlib.compress(b"x" * 65536)
        for size in (0, 16):
            decoder = Mock(wraps=zlib.decompressobj())
            with self.subTest(size=size), patch.object(zlib, "decompressobj", return_value=decoder):
                with self.assertRaises(CompressionError):
                    self._decode(chunk, size)
                decoder.decompress.assert_called_once_with(chunk, size + 1)
                decoder.flush.assert_not_called()


@unittest.skipIf(zstd is None, "zstandard is optional; CI installs the real codec")
class TestCompressionCompatibility(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test-compression-compatibility")
        for owner in (Compression, ZStandardDictionary):
            singleton = patch.object(owner, "_Instance", None)
            singleton.start()
            self.addCleanup(singleton.stop)
        with patch("octoeverywhere.compression.multiprocessing.cpu_count", return_value=3):
            self.compression = Compression(self.logger, "")
        Compression._Instance = self.compression #pylint: disable=protected-access
        self.assertTrue(self.compression.CanUseZStandardLib)
        self.assertEqual(ZStandardDictionary.Get().PreTrainedDict.dict_id(), 1)

    def test_decodes_legacy_single_message(self):
        with CompressionContext(self.logger) as context:
            result = self.compression.Decompress(
                context, Buffer(LEGACY_SINGLE), len(PAYLOADS[0]), True, DataCompression.ZStandard
            )
            self.assertEqual(result.Get(), PAYLOADS[0])

    def test_decodes_server_single_message_without_dictionary(self):
        with CompressionContext(self.logger) as context:
            result = self.compression.Decompress(
                context, Buffer(SERVER_SINGLE), len(PAYLOADS[0]), True, DataCompression.ZStandard
            )
            self.assertEqual(result.Get(), PAYLOADS[0])

    def test_decodes_legacy_stream_without_waiting_for_frame_end(self):
        with CompressionContext(self.logger) as context:
            for index, (compressed, expected) in enumerate(zip(LEGACY_STREAM, PAYLOADS)):
                result = self.compression.Decompress(
                    context, Buffer(compressed), len(expected), index == len(PAYLOADS) - 1, DataCompression.ZStandard
                )
                self.assertEqual(result.Get(), expected)

    def test_single_message_preserves_wire_metadata_and_dictionary(self):
        with CompressionContext(self.logger) as encoder, CompressionContext(self.logger) as decoder:
            encoder.SetTotalCompressedSizeOfData(len(PAYLOADS[0]))
            result = self.compression.Compress(encoder, Buffer(PAYLOADS[0]))
            self.assertEqual(result.CompressionType, 3)
            self.assertEqual(result.UncompressedSize, len(PAYLOADS[0]))
            frame = zstd.get_frame_parameters(result.Bytes.Get())
            self.assertEqual(frame.dict_id, 1)
            self.assertEqual(frame.content_size, len(PAYLOADS[0]))
            decoded = self.compression.Decompress(
                decoder, result.Bytes, result.UncompressedSize, True, result.CompressionType
            )
            self.assertEqual(decoded.Get(), PAYLOADS[0])

    def test_stream_messages_decode_individually_with_known_or_unknown_total(self):
        for knownSize in (False, True):
            with self.subTest(known_size=knownSize):
                with CompressionContext(self.logger) as encoder, CompressionContext(self.logger) as decoder:
                    if knownSize:
                        encoder.SetTotalCompressedSizeOfData(sum(len(payload) for payload in PAYLOADS))
                    for index, payload in enumerate(PAYLOADS):
                        result = self.compression.Compress(encoder, Buffer(payload))
                        decoded = self.compression.Decompress(
                            decoder, result.Bytes, len(payload), index == len(PAYLOADS) - 1, result.CompressionType
                        )
                        self.assertEqual(decoded.Get(), payload)

    def test_pooled_codecs_can_start_fresh_after_unfinished_stream(self):
        with CompressionContext(self.logger) as encoder, CompressionContext(self.logger) as decoder:
            result = self.compression.Compress(encoder, Buffer(PAYLOADS[0]))
            self.assertEqual(
                self.compression.Decompress(decoder, result.Bytes, len(PAYLOADS[0]), False, result.CompressionType).Get(),
                PAYLOADS[0],
            )
            compressor = encoder.Compressor
            decompressor = decoder.Decompressor
        with CompressionContext(self.logger) as encoder, CompressionContext(self.logger) as decoder:
            encoder.SetTotalCompressedSizeOfData(len(PAYLOADS[2]))
            result = self.compression.Compress(encoder, Buffer(PAYLOADS[2]))
            decoded = self.compression.Decompress(decoder, result.Bytes, len(PAYLOADS[2]), True, result.CompressionType)
            self.assertEqual(decoded.Get(), PAYLOADS[2])
            self.assertIs(encoder.Compressor, compressor)
            self.assertIs(decoder.Decompressor, decompressor)


    def test_close_waits_for_both_directions(self) -> None:
        """Hold both callbacks open to reproduce teardown during native zstd calls."""
        context = CompressionContext(self.logger)
        writing, reading = threading.Event(), threading.Event()
        allowWrite, allowRead = threading.Event(), threading.Event()
        write, read = context.write, context.read

        def blockedWrite(data:bytes) -> None:
            writing.set()
            self.assertTrue(allowWrite.wait(5))
            write(data)

        def blockedRead(size:int) -> ByteLikeOrMemoryView:
            reading.set()
            self.assertTrue(allowRead.wait(5))
            return read(size)

        with patch.object(context, "write", blockedWrite), patch.object(context, "read", blockedRead), ThreadPoolExecutor(3) as pool:
            try:
                outbound = pool.submit(context.Compress, Buffer(PAYLOADS[0]))
                inbound = pool.submit(context.Decompress, Buffer(LEGACY_STREAM[0]), len(PAYLOADS[0]), False)
                self.assertTrue(writing.wait(3))
                self.assertTrue(reading.wait(3))
                close = pool.submit(context.__exit__, None, None, None)
                deadline = time.monotonic() + 3
                while not context.IsClosed and time.monotonic() < deadline:
                    time.sleep(0.001)
                self.assertTrue(context.IsClosed)
                self.assertFalse(close.done())
                allowWrite.set()
                self.assertEqual(outbound.result(timeout=3).UncompressedSize, len(PAYLOADS[0]))
                self.assertFalse(close.done())
                self.assertFalse(self.compression.ZStandardDecompressorPool)
            finally:
                allowWrite.set()
                allowRead.set()
            self.assertEqual(inbound.result(timeout=3).Get(), PAYLOADS[0])
            close.result(timeout=3)

        context.__exit__(None, None, None)
        self.assertEqual(len(self.compression.ZStandardCompressorPool), 1)
        self.assertEqual(len(self.compression.ZStandardDecompressorPool), 1)
        with self.assertRaises(CompressionError):
            context.Compress(Buffer(PAYLOADS[0]))
        with self.assertRaises(CompressionError):
            context.Decompress(Buffer(LEGACY_SINGLE), len(PAYLOADS[0]), True)

    def test_single_message_retries_only_once_with_fresh_compressor(self) -> None:
        """A retry bypasses the pool and keeps the original wire dictionary."""
        assert zstd is not None
        bad = Mock()
        bad.compress.side_effect = zstd.ZstdError("failed compressor")
        self.compression.ZStandardCompressorPool.append(bad)
        with CompressionContext(self.logger) as encoder, CompressionContext(self.logger) as decoder:
            encoder.SetTotalCompressedSizeOfData(len(PAYLOADS[0]))
            with self.assertLogs(self.logger, "WARNING"):
                result = encoder.Compress(Buffer(PAYLOADS[0]))
            self.assertEqual(decoder.Decompress(result.Bytes, len(PAYLOADS[0]), True).Get(), PAYLOADS[0])
        self.assertEqual(self.compression.ZStandardCompressorCreatedCount, 2)
        self.assertNotIn(bad, self.compression.ZStandardCompressorPool)

        with patch.object(self.compression, "RentZStandardCompressor", return_value=bad) as rent:
            with self.assertLogs(self.logger, "WARNING"), CompressionContext(self.logger) as encoder:
                encoder.SetTotalCompressedSizeOfData(len(PAYLOADS[0]))
                with self.assertRaises(CompressionError):
                    encoder.Compress(Buffer(PAYLOADS[0]))
            self.assertEqual(rent.call_count, 2)
            rent.assert_called_with(forceNew=True)
        self.assertNotIn(bad, self.compression.ZStandardCompressorPool)

    def test_cancelled_known_length_drops_partial_frame(self) -> None:
        """Closing early must not override the request failure with a size error, or affect the compressor's next user."""
        with self.assertRaisesRegex(ValueError, "request cancelled"):
            with CompressionContext(self.logger) as encoder:
                encoder.SetTotalCompressedSizeOfData(len(PAYLOADS[0]) + 1)
                encoder.Compress(Buffer(PAYLOADS[0]))
                raise ValueError("request cancelled")
        with CompressionContext(self.logger) as encoder, CompressionContext(self.logger) as decoder:
            encoder.SetTotalCompressedSizeOfData(sum(len(payload) for payload in PAYLOADS))
            for payload in PAYLOADS:
                result = encoder.Compress(Buffer(payload))
                self.assertEqual(decoder.Decompress(result.Bytes, len(payload), False).Get(), payload)
        # The compressor still works, so making a new one after every cancel would be reported as a leak.
        self.assertEqual(self.compression.ZStandardCompressorCreatedCount, 1)

    def test_failed_stream_is_not_replayed_or_pooled(self) -> None:
        """Once a block was sent, a fresh compressor cannot replace its history."""
        assert zstd is not None
        with CompressionContext(self.logger) as encoder:
            encoder.Compress(Buffer(PAYLOADS[0]))
            with patch.object(encoder, "write", side_effect=zstd.ZstdError("failed stream")):
                with self.assertRaises(CompressionError):
                    encoder.Compress(Buffer(PAYLOADS[1]))
            with self.assertRaises(CompressionError):
                encoder.Compress(Buffer(PAYLOADS[2]))
        self.assertFalse(self.compression.ZStandardCompressorPool)
        self.assertEqual(self.compression.ZStandardCompressorCreatedCount, 1)

    def test_invalid_frames_do_not_poison_pool(self) -> None:
        """Corrupt data and an incorrect declared size both fail the stream."""
        for frame in (b"corrupt data", LEGACY_SINGLE, LEGACY_STREAM[0]):
            with self.subTest(frame=frame), CompressionContext(self.logger) as decoder:
                with self.assertRaises(CompressionError):
                    decoder.Decompress(Buffer(frame), len(PAYLOADS[0]) + 1, frame != LEGACY_STREAM[0])
            self.assertFalse(self.compression.ZStandardDecompressorPool)

    def test_worker_signals_stream_failure_without_resetting_session(self) -> None:
        """The service must distinguish a truncated request from successful EOF."""
        session = Mock()
        stream = OctoWebStream(args=(self.logger, 123, session))
        with patch.object(stream, "mainThread", side_effect=CompressionError("broken stream")), patch.object(Sentry, "OnException"):
            stream.run()
        session.OnSessionError.assert_not_called()
        session.WebStreamClosed.assert_called_once_with(123)
        session.Send.assert_called_once()
        buffer, offset, _ = session.Send.call_args[0]
        table = OctoStreamMessage.OctoStreamMessage.GetRootAs(buffer.GetBytesLike(), offset + 4).Context()
        assert table is not None
        message = WebStreamMsg.WebStreamMsg()
        message.Init(table.Bytes, table.Pos)
        self.assertEqual(message.StreamId(), 123)
        self.assertTrue(message.IsControlFlagsOnly())
        self.assertTrue(message.IsCloseMsg())
        self.assertFalse(message.IsDataTransmissionDone())
        self.assertFalse(message.CloseDueToRequestConnectionFailure())


if __name__ == "__main__":
    unittest.main()
