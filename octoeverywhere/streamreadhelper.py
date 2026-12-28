import socket
import threading
import weakref
from typing import Any, Optional, Tuple

from .buffer import Buffer


class _GuardedRelease:
    """Serialize cancellation with the start of one response's release_conn()."""

    def __init__(self, release:Any) -> None:
        # The response owns this callable. Don't keep the response alive in a cycle.
        self._release = weakref.WeakMethod(release)
        self._lock = threading.Lock()
        self._released = False
        self._interrupted = False

    def Interrupt(self, rawResponse:Any) -> None:
        # The shared WebSocket thread must never wait for a reader. If the lock
        # is busy, another interrupt or the release is already in progress.
        if not self._lock.acquire(blocking=False): #pylint: disable=consider-using-with
            return
        try:
            if not self._released and not self._interrupted:
                self._interrupted = True
                StreamReadHelper._ShutdownRead(rawResponse) #pylint: disable=protected-access
        finally:
            self._lock.release()

    def __call__(self) -> None:
        # urllib3 puts the connection back BEFORE clearing response.connection.
        # Revoke the right to interrupt it before entering that window. Never
        # hold the lock while calling the pool, closing a socket or reading data.
        with self._lock:
            if self._released:
                return
            self._released = True
        release = self._release()
        if release is None:
            return
        try:
            if self._interrupted:
                # The last bytes may already be buffered when shutdown runs.
                # Recycle the connection object, but never its half-shut socket.
                connection = release.__self__.connection
                if connection is not None:
                    connection.close()
        finally:
            release()


# A helper to do more efficient readinto streams.
class StreamReadHelper:

    # A helper to check if we can use readinto on the underlying stream.
    @staticmethod
    def CanTryReadInto(rawResponse:Any) -> bool:
        return callable(getattr(rawResponse, "readinto", None))


    # A helper to check if we can use Read1 on the underlying stream.
    @staticmethod
    def CanTryRead1(rawResponse:Any) -> bool:
        if callable(getattr(rawResponse, "read1", None)):
            return True
        # The older urllib3 versions used by the Sonic Pad and PY 3.7 don't have read1, but the http.client response they wrap does.
        # Only use it when http.client doesn't know the body length, because older PY versions don't end the response when read1 reaches it.
        httpClientResponse = getattr(rawResponse, "_fp", None)
        return (callable(getattr(rawResponse, "_error_catcher", None))
                and callable(getattr(httpClientResponse, "read1", None))
                and getattr(httpClientResponse, "length", 0) is None)


    # Returns whatever data is ready, up to the read size, and only blocks if nothing is ready yet. Empty bytes means the body is done.
    # A normal read blocks until it has the full read size, which would hold back small pieces of live data, like a log line.
    # This must only be called if CanTryRead1 returned True.
    @staticmethod
    def Read1(rawResponse:Any, readSize:int) -> bytes:
        read1 = getattr(rawResponse, "read1", None)
        if callable(read1):
            return read1(readSize) #pyright: ignore[reportReturnType]
        # This is what read1 does in newer urllib3 versions. The error catcher converts any errors to urllib3 errors
        # and gives the connection back to be reused when the body ends.
        #pylint: disable=protected-access
        with rawResponse._error_catcher():
            return rawResponse._fp.read1(readSize)


    @staticmethod
    def PrepareForInterrupt(rawResponse:Any) -> None:
        # Install once, before the first read and before publishing this response
        # to Close(). Only change this response, never its session or shared pool.
        release = getattr(rawResponse, "release_conn", None)
        owner = getattr(release, "__self__", None)
        if owner is not None and getattr(owner, "_pool", None) is not None and getattr(owner, "connection", None) is not None:
            try:
                owner.release_conn = _GuardedRelease(release)
            except (AttributeError, TypeError):
                # An adapter may expose a read-only method. Leave cancellation
                # to its timeout if we can't guard the handoff.
                return


    @staticmethod
    def InterruptRead(rawResponse:Any) -> None:
        release = getattr(rawResponse, "release_conn", None)
        if isinstance(release, _GuardedRelease):
            release.Interrupt(rawResponse)
        elif getattr(getattr(release, "__self__", None), "_pool", None) is None:
            # Custom streams without a connection pool don't need a handoff.
            StreamReadHelper._ShutdownRead(rawResponse)


    # Wakes up a thread that's blocked reading the response body, so it isn't stuck until the read timeout if the server went quiet.
    # This only shuts down the read side of the socket. The thread doing the read must still close the response, since it's not safe to close it during a read.
    # This never blocks or throws, so it can be called from any thread at any time, including the shared websocket thread.
    @staticmethod
    def _ShutdownRead(rawResponse:Any) -> None:
        try:
            shutdown = getattr(rawResponse, "shutdown", None)
            if callable(shutdown):
                shutdown()
            else:
                # Older urllib3 versions don't have shutdown. The response only holds this file until its body ends, so this can't be the socket
                # of a connection that was already given back to be reused. It's also set for "Connection: close" responses, unlike the connection's socket.
                rawResponse._fp.fp.raw._sock.shutdown(socket.SHUT_RD) #pylint: disable=protected-access
        except Exception:
            # The read can end and let go of the socket at any point while we do this, which can throw almost anything. For example, urllib3's
            # shutdown can throw a TypeError. No matter what it was, there's nothing left to interrupt.
            pass


    # This is the most ideal way to read, where there's an existing bytearray buffer that we can read into, and the underlying stream supports readinto.
    # This will continue reading until the requested number of bytes is read or the end of the stream is reached.
    @staticmethod
    def ReadIntoByteArrayFull(rawResponse:Any, targetBuffer:bytearray, offset:int, readSize:int, useReadInto:bool = True) -> Tuple[int, bool]:
        totalBytesRead = 0
        while totalBytesRead < readSize:
            bytesRead, useReadInto = StreamReadHelper.ReadIntoByteArray(rawResponse, targetBuffer, offset + totalBytesRead, readSize - totalBytesRead, useReadInto)
            if bytesRead == 0:
                break
            totalBytesRead += bytesRead
        return totalBytesRead, useReadInto


    # This is the most ideal way to read, where there's an existing bytearray buffer that we can read into, and the underlying stream supports readinto.
    # This will only do one read and will return up to the number of bytes requested.
    @staticmethod
    def ReadIntoByteArray(rawResponse:Any, targetBuffer:bytearray, offset:int, readSize:int, useReadInto:bool = True) -> Tuple[int, bool]:
        if readSize <= 0:
            return 0, useReadInto

        # Try to use readinto if we can, but if we can't, just use read.
        if useReadInto:
            readInto = getattr(rawResponse, "readinto", None)
            if callable(readInto):
                with memoryview(targetBuffer) as bufferView:
                    with bufferView[offset:offset + readSize] as targetView:
                        try:
                            bytesRead: Optional[int] = readInto(targetView) #pyright: ignore[reportAssignmentType]
                            if bytesRead is None:
                                return 0, True
                            return bytesRead, True
                        except (AttributeError, NotImplementedError, TypeError):
                            useReadInto = False
            else:
                useReadInto = False

        # If we can't use readinto, just use read and copy the data into the target buffer.
        data = rawResponse.read(readSize)
        if data is None or len(data) == 0:
            return 0, useReadInto
        bytesRead = len(data)
        targetBuffer[offset:offset + bytesRead] = data
        return bytesRead, useReadInto


    # This isn't much better than a normal read. The only advantage of using readinto here is that we return the data in a bytearray instead of a bytes, which is a little more flexible.
    @staticmethod
    def ReadBuffer(rawResponse:Any, readSize:int, useReadInto:bool = True) -> Tuple[Optional[Buffer], bool]:
        if readSize <= 0:
            return Buffer(bytearray()), useReadInto

        # Try to use readinto if we can, but if we can't, just use read.
        if useReadInto:
            readInto = getattr(rawResponse, "readinto", None)
            if callable(readInto):
                targetBuffer = bytearray(readSize)
                bytesRead, useReadInto = StreamReadHelper.ReadIntoByteArray(rawResponse, targetBuffer, 0, readSize, useReadInto)
                if bytesRead == 0:
                    return None, useReadInto
                if bytesRead < readSize:
                    del targetBuffer[bytesRead:]
                return Buffer(targetBuffer), useReadInto
            useReadInto = False

        # If we can't use readinto, just use read and return a buffer.
        data = rawResponse.read(readSize)
        if data is None or len(data) == 0:
            return None, useReadInto
        return Buffer(data), useReadInto


    @staticmethod
    def RecvInto(socketObj:Any, targetBuffer:bytearray, offset:int, readSize:int) -> int:
        if readSize <= 0:
            return 0
        bufferView = memoryview(targetBuffer)
        targetView = bufferView[offset:offset + readSize]
        try:
            return int(socketObj.recv_into(targetView, readSize))
        finally:
            targetView.release()
            bufferView.release()
