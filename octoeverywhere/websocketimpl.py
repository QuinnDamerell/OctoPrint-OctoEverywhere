from collections import deque
import ssl
import weakref
import socket
import time
import threading
import logging
from typing import Any, Deque, Dict, List, Callable, Optional, Tuple

import certifi
import octowebsocket

from octowebsocket import WebSocketApp

from .interfaces import WebSocketOpCode, IWebSocketClient
from .buffer import Buffer
from .weakcallback import WeakCallback
from .sentry import Sentry


# This class gives a bit of an abstraction over the normal ws
class Client(IWebSocketClient):

    # This is the max size of the send queue. If the send queue exceeds this size, the send function will block until it goes back down.
    # We need to be aware of low memory devices, so we don't want to set it too high. We also don't want the queue to be too deep, or the plugin will become
    # unresponsive to the user because all the send calls will be blocked until the queue goes down.
    # On healthy connections, the socket will be writing super fast and the queue will never build up more than a few kb.
    #
    # To test the current size, we adjusted this buffer size and the delay we sleep before checking again using a large download file directly on our hardwired klipper printer.
    # At 10MB and 100ms delay, it was only impacted by a very small amount, from about 240mbps to 230mbps.
    c_MaxSendQueueSizeBytes = 10 * 1024 * 1024
    c_SocketSendBufferBytes = 512 * 1024
    c_SocketReceiveBufferBytes = 512 * 1024
    c_SendQueueBackpressureLogIntervalSec = 5.0


    # Allows us to still enable the websocket debug logs if we want.
    @staticmethod
    def SetWebsocketDebuggingLevel(debug:bool) -> None:
        # The websocket lib logs quite a lot of stuff, even to info. It will also always logs errors,
        # even after our handler had handled them. So we will disable it by default.
        wsLibLogger = logging.getLogger("websocket")
        if debug is False:
            wsLibLogger.disabled = True
            return
        wsLibLogger.disabled = False
        wsLibLogger.setLevel(logging.DEBUG)


    def __init__(
                self,
                url:str,
                onWsOpen:Optional[Callable[[IWebSocketClient], None]]=None,
                onWsData:Optional[Callable[[IWebSocketClient, Buffer, WebSocketOpCode], None]]=None,
                onWsClose:Optional[Callable[[IWebSocketClient], None]]=None,
                onWsError:Optional[Callable[[IWebSocketClient, Exception], None]]=None,
                headers:Optional[Dict[str, str]]=None,
                subProtocolList:Optional[List[str]]=None
                ) -> None:

        # Set the default timeout for the socket. There's no other way to do this than this global var, and it will be shared by all websockets.
        # This is used when the system is writing or receiving, but not when it's waiting to receive, as that's a select()
        # We set it to be something high because most all errors will be handled other ways, but this prevents the websocket from hanging forever.
        # The value is in seconds, we currently set it to 10 minutes.
        octowebsocket.setdefaulttimeout(10 * 60)

        # Since we also fire onWsError if there is a send error, we need to capture
        # the callback and have some vars to ensure it only gets fired once.
        self.clientWsErrorCallback = WeakCallback(onWsError) if onWsError else None
        self.clientWsCloseCallback = WeakCallback(onWsClose) if onWsClose else None
        self.wsErrorCallbackLock = threading.Lock()
        self.hasFiredWsErrorCallback = False
        self.hasFiredCloseCallback = False
        self.hasPendingErrorCallbackFire = False
        self.hasDeferredCloseCallbackDueToPendingErrorCallback = False
        self.disableCertCheck = False

        # We use a send queue thread because it allows us to process downloads about 2x faster.
        # This is because the downstream work of the WS can be made faster if it's done in parallel
        # One lock protects the queue, its byte count and shutdown. This makes admission
        # atomic with close, and lets us wake blocked producers before waiting on the socket.
        self.SendQueue:Deque[SendQueueContext] = deque()
        self.SendQueueLock = threading.Condition()
        self.SendQueueDataSizeBytes = 0
        self.SendQueueThreadHasRun = False
        self.SendQueueLastBackpressureLogSec = -self.c_SendQueueBackpressureLogIntervalSec
        self.cancelEvent = threading.Event()

        #
        # Important!
        # We want to hold all callbacks the client gave us as weak and not hold any strong refs to ourself in those callbacks, to prevent circular references that can lead to memory leaks.
        weakSelf = weakref.ref(self)
        weakOnWsOpen = WeakCallback(onWsOpen) if onWsOpen else None
        def OnOpen(ws:WebSocketApp):
            strongSelf = weakSelf()
            if strongSelf is None or strongSelf.isClosed:
                # Older octowebsocket builds can finish connecting after Close detached
                # the app. Close the late socket itself, even when no callback was supplied.
                ws.close() #pyright: ignore[reportUnknownMemberType]
                return
            # octowebsocket 1.10.0 still reports the last frame's CONT opcode to on_data
            # even though extract() identified the complete message as TEXT or BINARY.
            # Correct only this socket's assembled fragments. Keep the library's normal
            # fast path for single frames and its handling of interleaved control frames.
            Client._PreserveFragmentOpcode(getattr(ws, "sock", None))
            if weakOnWsOpen is None:
                return
            strongOnWsOpen = weakOnWsOpen.GetStrongRef()
            if strongOnWsOpen is not None and not strongSelf.isClosed:
                strongOnWsOpen(strongSelf)

        # Note that the API says this only takes one arg, but after looking into the code
        # _get_close_args will try to send 3 args sometimes. There have been client errors showing that
        # sometimes it tried to send 3 when we only accepted 1.
        def OnClosed(ws:WebSocketApp, code:Any, msg:Any):
            strongSelf = weakSelf()
            if strongSelf is None:
                return
            strongSelf._Close() #pylint: disable=protected-access
            strongSelf._FireCloseCallback() #pylint: disable=protected-access

        weakOnData = WeakCallback(onWsData) if onWsData else None
        def OnData(ws:WebSocketApp, buffer:bytearray, msgType:int, msgFin:bool):
            # Note, we only fire on data when the msgFin is True!
            # OnData is called each time a chunk arrives and then when the full buffer is received.
            # To make things more simple, we only worry about the full buffer.
            if not msgFin:
                return
            if weakOnData is None:
                return
            strongSelf = weakSelf()
            strongOnData = weakOnData.GetStrongRef()
            if strongSelf is not None and not strongSelf.isClosed and strongOnData is not None:
                strongOnData(strongSelf, Buffer(buffer), WebSocketOpCode.FromWsLibInt(msgType))

        def OnError(ws:WebSocketApp, exception:Exception):
            # For this special case, call our function.
            strongSelf = weakSelf()
            if strongSelf is None:
                return
            strongSelf.handleWsError(exception)

        # Create the websocket.
        # This will be cleared by the Close function to ensure we don't get any circular references.
        self.Ws:Optional[WebSocketApp] = WebSocketApp(url,
                                  on_open = OnOpen,
                                  on_close = OnClosed,
                                  on_error = OnError,
                                  on_data = OnData,
                                  header = headers,
                                  subprotocols = subProtocolList
        )
        # Close can race the handoff into run_forever, which resets keep_running.
        # In 1.10.0 the library checks this event before dialing and again after the handshake.
        self.Ws.cancel_event = self.cancelEvent


    @property
    def isClosed(self) -> bool:
        return self.cancelEvent.is_set()


    @staticmethod
    def _PreserveFragmentOpcode(sock:Any) -> None:
        assembler = getattr(sock, "cont_frame", None)
        if assembler is None or getattr(assembler, "fire_cont_frame", True):
            return

        # Only adapt the library's bound Python method. A different implementation
        # or a socket we already adapted must keep its existing callback.
        extract = getattr(getattr(assembler, "extract", None), "__func__", None)
        if extract is None:
            return

        try:
            # Keep no strong reference back to the assembler from its own callback.
            owner = weakref.ref(assembler)

            def extractMessage(frame:Any) -> Tuple[int, Any]:
                opcode, complete = extract(owner(), frame)
                if complete.opcode == WebSocketOpCode.CONT.value:
                    complete.opcode = opcode
                return opcode, complete

            assembler.extract = extractMessage
        except (AttributeError, TypeError):
            # An immutable socket adapter must still receive the open callback.
            return


    # This has it's own function so the caller very explicitly has to call it, rather than it being an init overload.
    # If set to true, this websocket connection will not validate the cert it's connecting to. This should only be done locally!
    def SetDisableCertCheck(self, disable:bool):
        self.disableCertCheck = disable


    # Runs the websocket blocking until it closes.
    def RunUntilClosed(self, pingIntervalSec:Optional[int]=None, pingTimeoutSec:Optional[int]=None, pingPayload:str="") -> None:
        #
        # The client sends keep-alive pings every 30 seconds by default.
        #
        # skip_utf8_validation=True is important, because otherwise we waste a lot of time doing slow, py based validation code.
        #
        # Important note! This websocket lib won't use certify which a Root CA store that mirrors what firefox uses.
        # Since let's encrypt updated their CA root, we need to use certify's root or the connection will likely fail.
        # The requests lib already does this, so we only need to worry about it for websockets.
        # Another important note!
        #
        # The ping_timeout is used to timeout the select() call when the websocket is waiting for data. There's a bug in the WebSocketApp
        # where it will call select() after the socket is closed, which makes select() hang until the time expires.
        # Thus we need to keep the ping_timeout low, so when this happens, it doesn't hang forever.
        if pingTimeoutSec is None or pingTimeoutSec <= 0 or pingTimeoutSec > 60:
            pingTimeoutSec = 20
        # Ensure that the ping timeout is set, otherwise the websocket will hang forever if the connection is lost.
        # This is also important to ensure that NAT routers and load balancers keep the connection alive.
        if pingIntervalSec is None or pingIntervalSec <= 0:
            pingIntervalSec = 30

        # This client is single-use. A second run must never close the first one's socket.
        with self.SendQueueLock:
            if self.SendQueueThreadHasRun:
                return
            self.SendQueueThreadHasRun = True
            ws = self.Ws

        try:
            if ws is None:
                return
            # Do validation on the ping interval and timeout.
            # The API requires the timeout be less than the interval.
            if pingTimeoutSec >= pingIntervalSec:
                pingTimeoutSec = pingIntervalSec - 1
            if pingIntervalSec > 0 and pingTimeoutSec <= 0:
                raise Exception("The ping timeout must be greater than 0.")

            # Only if the client explicated called the function to disable this will we turn off cert verification.
            sslopt={"ca_certs":certifi.where()}
            if self.disableCertCheck:
                sslopt = {"cert_reqs":  ssl.CERT_NONE, "check_hostname": False}

            threading.Thread(target=self._SendQueueThread, daemon=True).start()
            if self.isClosed:
                return

            # Tune TCP behavior for lower-latency sends and better throughput on lossy links.
            sockopt:List[Tuple[int, int, int]] = [
                (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
                (socket.SOL_SOCKET, socket.SO_SNDBUF, self.c_SocketSendBufferBytes),
                (socket.SOL_SOCKET, socket.SO_RCVBUF, self.c_SocketReceiveBufferBytes),
            ]

            ws.run_forever( #pyright: ignore[reportUnknownMemberType]
                skip_utf8_validation=True,
                ping_interval=pingIntervalSec,
                ping_timeout=pingTimeoutSec,
                sslopt=sslopt,
                ping_payload=pingPayload,
                sockopt=sockopt
                )
        except Exception as e:
            # There's a compat issue where  run_forever will try to access "isAlive" when the socket is closing
            # "isAlive" apparently doesn't exist in some PY versions of thread, so this throws. We will ignore that error,
            # But for others we will call OnError.
            #
            # If it is the error message we will just return indication that the socket is closed.
            msg = str(e)
            if "'Thread' object has no attribute 'isAlive'" not in msg:
                self.handleWsError(e)
        finally:
            # The peer may have closed cleanly, or startup may have failed before
            # on_close could run. Both paths must stop the sender and notify once.
            self._Close()
            self._FireCloseCallback()


    # Runs the websocket async.
    def RunAsync(self):
        try:
            threading.Thread(target=self.RunUntilClosed, daemon=True).start()
        except RuntimeError:
            # The caller can hold a stream lock needed by the callbacks. No run was
            # started, so clean up and propagate the failure without calling back inline.
            self._Close()
            raise


    def Close(self):
        self._Close()


    def _Close(self):
        with self.SendQueueLock:
            if self.isClosed:
                return
            self.cancelEvent.set()
            ws = self.Ws
            self.Ws = None
            self.SendQueue.clear()
            self.SendQueueDataSizeBytes = 0
            self.SendQueueLock.notify_all()

        # Now ensure the websocket is closing. Since it most likely already is, ignore any exceptions.
        try:
            if ws is not None:
                ws.close() #pyright: ignore[reportUnknownMemberType]
        except Exception as e:
            # This is a known bug in the websocket class, it happens when the WS is closing.
            if isinstance(e, AttributeError) and "object has no attribute 'close'" in str(e):
                # We don't have a logger, sooooooo
                print("Websocket closed due to: 'NoneType' object has no attribute 'close'")
            else:
                Sentry.OnException("Websocket fireWsErrorCallbackThread close exception", e)


    def _FireCloseCallback(self):
        with self.wsErrorCallbackLock:
            if self.hasFiredCloseCallback:
                return
            if self.hasPendingErrorCallbackFire:
                self.hasDeferredCloseCallbackDueToPendingErrorCallback = True
                return
            self.hasFiredCloseCallback = True
        if self.clientWsCloseCallback:
            cb = self.clientWsCloseCallback.GetStrongRef()
            if cb is not None:
                try:
                    cb(self)
                except Exception as e:
                    Sentry.OnException("Websocket close callback exception", e)


    # This can be called from our logic internally in this class or from the websocket class itself
    def handleWsError(self, exception:Exception):

        with self.wsErrorCallbackLock:
            # In-flight I/O can fail during a requested or clean peer close.
            if self.isClosed or self.hasFiredCloseCallback:
                return

            # Since this callback can be fired from many sources, we want to ensure it only
            # gets fired once.
            if self.hasFiredWsErrorCallback:
                return
            self.hasFiredWsErrorCallback = True

            # This is important to set, to prevent a race between close being called before the error callback is fired.
            self.hasPendingErrorCallbackFire = True

        # To prevent locking issues or other issues, spin off a thread to fire the callback.
        # This prevents the case where send() fires the callback, we don't want to overlap the
        # send path callback.
        callbackThread = threading.Thread(target=self.fireWsErrorCallbackThread, args=(exception, ))
        try:
            callbackThread.start()
        except RuntimeError as e:
            # If the device has run out of threads, we still have to fire the callbacks and close the socket.
            # Otherwise the pending error flag prevents the close callback from ever being delivered.
            try:
                self.fireWsErrorCallbackThread(exception)
            finally:
                # Report the thread failure itself, even if the original error was an expected disconnect.
                # This also preserves Sentry's existing restart policy for devices that support it.
                Sentry.OnException("Websocket failed to start the error callback thread.", e)


    def fireWsErrorCallbackThread(self, exception:Exception):
        try:
            # Fire the error callback.
            if self.clientWsErrorCallback:
                cb = self.clientWsErrorCallback.GetStrongRef()
                if cb is not None:
                    cb(self, exception)
        except Exception as e :
            Sentry.OnException("Websocket client exception in fireWsErrorCallbackThread", e)

        # Transition to closed exactly once, without holding a lock across user code.
        with self.wsErrorCallbackLock:
            self.hasPendingErrorCallbackFire = False
            shouldFireCloseCallback = self.hasDeferredCloseCallbackDueToPendingErrorCallback
            self.hasDeferredCloseCallbackDueToPendingErrorCallback = False
        if shouldFireCloseCallback:
            self._FireCloseCallback()

        # Be sure we always close the WS
        self._Close()


    def Send(self, buffer:Buffer, msgStartOffsetBytes:Optional[int]=None, msgSize:Optional[int]=None, isData:bool=True) -> None:
        if isData:
            self.SendWithOptCode(buffer, msgStartOffsetBytes, msgSize, WebSocketOpCode.BINARY)
        else:
            self.SendWithOptCode(buffer, msgStartOffsetBytes, msgSize, WebSocketOpCode.TEXT)


    # Sends a buffer, with an optional message start offset and size.
    # If the message start offset and size are not provided, it's assumed the buffer starts at 0 and the size is the full buffer.
    # Providing a bytearray with room in the front allows the system to avoid copying the buffer.
    def SendWithOptCode(self, buffer:Buffer, msgStartOffsetBytes:Optional[int]=None, msgSize:Optional[int]=None, optCode=WebSocketOpCode.BINARY) -> None:
        try:
            # Make sure we have a buffer, this is invalid and it will also shutdown our send thread.
            if buffer is None:
                raise Exception("We tired to send a message to the websocket with a None buffer.")

            queuedDataSizeBytes = self._GetQueuedDataSizeBytes(buffer, msgStartOffsetBytes, msgSize)

            # Supply the remaining length explicitly for older clients when only
            # an offset was passed. They otherwise advertise the whole buffer.
            if msgSize is None and msgStartOffsetBytes is not None:
                msgSize = queuedDataSizeBytes

            while True:
                with self.SendQueueLock:
                    if self.isClosed:
                        return
                    if self.SendQueueDataSizeBytes <= self.c_MaxSendQueueSizeBytes:
                        self.SendQueue.append(SendQueueContext(buffer, msgStartOffsetBytes, msgSize, optCode, queuedDataSizeBytes))
                        self.SendQueueDataSizeBytes += queuedDataSizeBytes
                        if len(self.SendQueue) == 1:
                            self.SendQueueLock.notify()
                        return

                    # Wait for the queue to drain or close. The timeout only rate-limits
                    # the existing backpressure warning, which runs outside the lock.
                    nowSec = time.monotonic()
                    untilLogSec = self.SendQueueLastBackpressureLogSec + self.c_SendQueueBackpressureLogIntervalSec - nowSec
                    if untilLogSec > 0:
                        self.SendQueueLock.wait(untilLogSec)
                        continue
                    self.SendQueueLastBackpressureLogSec = nowSec
                    queuedBytes = self.SendQueueDataSizeBytes
                logger = logging.getLogger("octoeverywhere.websocketimpl")
                logger.warning("WebSocket send queue is too large. Blocking until it drains. Current size: %.2f KB", queuedBytes/1024.0)
        except Exception as e:
            self.handleWsError(e)


    def _SendQueueThread(self):
        try:
            while True:
                with self.SendQueueLock:
                    while not self.SendQueue and not self.isClosed:
                        self.SendQueueLock.wait()
                    ws = self.Ws
                    if ws is None or self.isClosed:
                        return
                    context = self.SendQueue.popleft()

                # Keep the in-flight payload in the byte count, but never hold the queue
                # lock during I/O. Use a zero mask to avoid XOR work on low-end devices.
                dataToSend:Any = context.Buffer.Get()
                ws.send(dataToSend, context.OptCode.ToWsLibInt(), False, context.MsgStartOffsetBytes, context.MsgSize)
                sentBytes = context.QueuedSizeBytes
                del context, dataToSend  # Do not retain the last large payload while idle.
                with self.SendQueueLock:
                    if self.isClosed:
                        return
                    wasFull = self.SendQueueDataSizeBytes > self.c_MaxSendQueueSizeBytes
                    self.SendQueueDataSizeBytes -= sentBytes
                    if wasFull and self.SendQueueDataSizeBytes <= self.c_MaxSendQueueSizeBytes:
                        self.SendQueueLock.notify_all()
        except Exception as e:
            self.handleWsError(e)
        finally:
            self._Close()


    # Support using with:
    def __enter__(self):
        return self


    # Support using with;
    def __exit__(self, exc_type:Any, exc_value:Any, traceback:Any):
        self.Close()


    # When the object is deleted, make sure the threads are cleaned up.
    def __del__(self):
        try:
            if self.Ws is not None and self.Ws.keep_running:
                print("THIS SHOULD NEVER HAPPEN! Websocket was deleted without being closed.")
            # Ensure we are fully closed.
            self.Close()
        except Exception:
            pass


    def _GetQueuedDataSizeBytes(self, buffer:Buffer, msgStartOffsetBytes:Optional[int], msgSize:Optional[int]) -> int:
        length = len(buffer.Get())
        offset = 0 if msgStartOffsetBytes is None else msgStartOffsetBytes
        size = length - offset if msgSize is None else msgSize
        if offset < 0 or size < 0 or offset + size > length:
            raise ValueError("Invalid websocket send message size.")
        return size


class SendQueueContext():
    def __init__(self, buffer:Buffer, msgStartOffsetBytes:Optional[int] = None, msgSize:Optional[int] = None, optCode=WebSocketOpCode.BINARY, queuedSizeBytes:int=0) -> None:
        self.Buffer = buffer
        self.MsgStartOffsetBytes = msgStartOffsetBytes
        self.MsgSize = msgSize
        self.OptCode = optCode
        self.QueuedSizeBytes = queuedSizeBytes
