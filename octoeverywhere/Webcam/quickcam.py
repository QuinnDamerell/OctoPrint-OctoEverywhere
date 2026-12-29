import logging
import threading
import subprocess
import selectors
import struct
import ssl
import socket
import time
import os
import signal
from email.message import Message
from weakref import WeakKeyDictionary

from enum import Enum
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from typing import Any, Callable, Dict, List, Optional, Tuple

from octoeverywhere.sentry import Sentry
from octoeverywhere.interfaces import IQuickCam
from octoeverywhere.buffer import Buffer, BufferOrNone, ByteLike
from octoeverywhere.httpresult import HttpResult, HttpResultOrNone
from octoeverywhere.interfaces import IWebcamPlatformHelper
from octoeverywhere.streamreadhelper import StreamReadHelper

from .webcamutil import WebcamUtil
from ..octohttprequest import OctoHttpRequest
from .webcamsettingitem import WebcamSettingItem
from .webcamstreaminstance import WebcamStreamInstance



# Indicates the stream type for the QuickCam class.
# The NotSupported means that the URL parsed isn't supported by QuickCam.
class QuickCamStreamTypes(Enum):
    NotSupported = 0
    RTSP = 1
    WebSocket = 2
    JMPEG = 3

    # Makes to str() cast not to include the class name.
    def __str__(self):
        return self.name


# This is a helper class that manages active instances of QuickCam and allows all requests for the same URL to share a common stream.
class QuickCamManager:

    # Used by some systems to limit the FPS to the webcam server. We need to make sure it stays common so we don't strip it from the QuickCam URL.
    # This value must stay lower case!
    c_FpsGetParam = "fps"

    # Used on some platforms when we know the stream is jmpeg, we add this to the URL so we can identify it easily.
    c_JMpegExtension = ".mjpg"

    # The only query params we keep when normalizing a QuickCam URL. (see _NormalizeQuickCamUrl)
    # Anything not on this list is dropped, since it's assumed to be cache busting noise, which would prevent
    # streams from being shared and would spin up a new QuickCam instance (and capture thread) per request.
    # Note the normalized URL is also the URL we actually connect to, so anything the webcam server needs
    # to serve the stream - auth included - must be on this list!
    # These values must all stay lower case, the compare is done against a lowercased param name.
    c_AllowedGetParams = frozenset([
        # Endpoint and stream selection. These are part of the URL contract, dropping them changes what's returned.
        "action",                                                   # mjpg-streamer, ustreamer, camera-streamer (action=stream|snapshot)
        "cmd",                                                      # Reolink (cmd=Snap|Video)
        "src",                                                      # go2rtc
        "channel", "subtype", "subject", "stream", "cam", "camera", # Dahua, Amcrest, Hikvision, OpenIPC, thingino, go2rtc
        # Auth. Some setups put creds or a signed token in the query string, stripping them results in a 401.
        "token", "access_token", "accesstoken", "auth", "authtoken",
        "apikey", "api_key", "key",
        "user", "username", "usr", "password", "passwd", "pwd",
        "sig", "signature", "session", "sessionid",
        # Stream quality and format, which are meaningful to the server and safe to keep.
        c_FpsGetParam,
        "quality", "resolution", "width", "height", "w", "h",
        "rotate", "bitrate", "br", "codec", "format", "mode",
    ])


    _Instance:"QuickCamManager" = None #pyright: ignore[reportAssignmentType]

    @staticmethod
    def Init(logger:logging.Logger, webcamPlatformHelperInterface:IWebcamPlatformHelper) -> None:
        QuickCamManager._Instance = QuickCamManager(logger, webcamPlatformHelperInterface)


    @staticmethod
    def Get() -> "QuickCamManager":
        return QuickCamManager._Instance


    def __init__(self, logger:logging.Logger, webcamPlatformHelperInterface:IWebcamPlatformHelper) -> None:
        self.Logger = logger
        self.WebcamPlatformHelperInterface = webcamPlatformHelperInterface
        self.QuickCamMap:Dict[str, QuickCam] = {}
        self.QuickCamMapLock = threading.Lock()
        # Discovery replaces the settings objects on refresh. Key optional streams by
        # those objects so a failed check expires on reconnect or a camera config change.
        self.MjpegCandidates:"WeakKeyDictionary[WebcamSettingItem, QuickCam]" = WeakKeyDictionary()


    def GetMjpegCandidateStream(self, settings:WebcamSettingItem, url:str) -> HttpResult:
        with self.QuickCamMapLock:
            qc = self.MjpegCandidates.get(settings)
            if qc is None or qc.Url != url:
                # Discovery URLs are stable. Preserve the exact query, including any
                # credentials or source parameters unknown to the cache-buster filter.
                qc = QuickCam(self.Logger, url, self.WebcamPlatformHelperInterface, isMjpegCandidate=True)
                self.MjpegCandidates[settings] = qc
        result = WebcamStreamInstance(self.Logger, qc).StartWebRequest()
        return result if result is not None else HttpResult.Error(404, url)


    # Given the webcam settings item, this will check if the settings item needs to use any of the supported QuickCam streaming capture methods.
    # On success, this will return a complete OctoHttpResult object, otherwise None
    def TryToGetSnapshot(self, webcamSettingsItem:WebcamSettingItem, allowStreamFallback:bool=True) -> HttpResultOrNone:
        # To know if we need to use Quick cam, we check the protocols.
        # We check both the snapshot and streaming URL, since we can get a snapshot from either
        url = webcamSettingsItem.SnapshotUrl
        t = QuickCam.GetStreamTypeFromUrl(url)
        if t == QuickCamStreamTypes.NotSupported:
            if not allowStreamFallback:
                return None
            url = webcamSettingsItem.StreamUrl
            t = QuickCam.GetStreamTypeFromUrl(url)
            if t == QuickCamStreamTypes.NotSupported:
                return None

        # Sanity check the URL is not None
        if url is None:
            return None

        # If we got here, then this is a URL type we need to use QuickCam for.
        # Get the QuickCam instance for this URL.
        qc = self._GetOrCreate(url)

        # Try to get a snapshot.
        img = qc.GetCurrentImage()
        if img is None:
            # If we can't get an image from a quick cam URL, no future system will be able to.
            # All of these URLs have prefixes like rtsp, ws, or jmpeg, so we can't get a snapshot from them.
            # So, don't return none, just return a failed http response.
            return HttpResult.Error(404, url)

        # If we get an image, return it!
        headers = {
            "Content-Type": "image/jpeg"
        }
        return HttpResult(200, headers, url, False, fullBodyBuffer=img)


    # Given the webcam settings item, this will check if the settings item needs to use any of the supported QuickCam streaming capture methods.
    # On failure, return None
    # On success, this will return a valid OctoHttpRequest that's fully filled out.
    # This must return an OctoHttpRequest object with a custom body read stream.
    def TryGetStream(self, webcamSettingsItem:WebcamSettingItem) -> HttpResultOrNone:
        # To know if we need to use Quick cam, we check the protocols.
        # We check both the snapshot and streaming URL, since we can get a snapshot from either
        url = webcamSettingsItem.StreamUrl
        t = QuickCam.GetStreamTypeFromUrl(url)
        if t == QuickCamStreamTypes.NotSupported:
            return None

        # Sanity check the URL is not None
        if url is None:
            return None

        # If we got here, then this is a url type we need to use QuickCam for.
        # Get the QuickCam instance for this URL.
        qc = self._GetOrCreate(url)

        # We must create a new instance of this class per stream to ensure all of the vars stay in it's context and the streams are cleaned up properly.
        # Create the stream instance and start the web request.
        sm = WebcamStreamInstance(self.Logger, qc)
        return sm.StartWebRequest()


    # Returns a QuickCam instances for this url. If auth is required, the auth should be added to the URL in the http:// style. Ex rtsp://username:password@hostname...
    # The QuickCam class will be shared across multiple instances, it's thread safe.
    def _GetOrCreate(self, url:str) -> "QuickCam":
        url = self._NormalizeQuickCamUrl(url)

        with self.QuickCamMapLock:
            # If it already exists, get it and return it.
            qc = self.QuickCamMap.get(url, None)
            if qc is not None:
                return qc

            # Otherwise create it.
            qc = QuickCam(self.Logger, url, self.WebcamPlatformHelperInterface)
            self.QuickCamMap[url] = qc
            return qc


    # Normalizes a webcam URL by stripping any query param that's not on the c_AllowedGetParams list.
    # This is used to key the QuickCamMap, so cache busting params (which are unique per request) don't
    # prevent streams from being shared. But it's also the URL we connect to, so any param the webcam
    # server actually needs - like an auth token - must be on the allow list or the request will fail.
    def _NormalizeQuickCamUrl(self, url:str) -> str:
        # Most URLs have no query string at all, so we can skip all of the parsing work and return them untouched.
        if "?" not in url:
            return url

        parts = urlsplit(url)
        allowedParams:List[Tuple[str, str]] = []
        strippedNames:List[str] = []
        for name, value in parse_qsl(parts.query, keep_blank_values=True):
            # Important! We need to keep some params around so they don't get lost when trying to control the server!
            if name.lower() in QuickCamManager.c_AllowedGetParams:
                allowedParams.append((name, value))
            else:
                strippedNames.append(name)

        if len(strippedNames) > 0:
            self.Logger.debug("_NormalizeQuickCamUrl stripped the query params [%s] from the QuickCam URL for normalization.", ", ".join(strippedNames))

        # SplitResult is a named tuple, so _replace is the supported way to swap out just the query string.
        return urlunsplit(parts._replace(query=urlencode(allowedParams)))


# This class handles webcam streaming from different streaming endpoints that aren't http.
# Right now it supports RTSP camera feeds and the Bambu Websocket based streaming protocol.
class QuickCam(IQuickCam):

    # The protocol definition of our special jmpeg streams.
    # Any requests using this protocol will be handled by the QuickCam_Jmpeg class.
    JMPEGProtocol = "jmpeg://"
    JMPEGProtocolSecure = "jmpegs://"

    # The amount of time the capture thread will stay connected before it will close.
    # Whenever an image is accessed, the time is reset.
    c_CaptureThreadTimeoutSec = 5

    # How often the stall out monitor will check for a stall.
    c_StallMonitorThreadCheckIntervalSec = 5


    def __init__(self, logger:logging.Logger, url:str, webcamPlatformHelperInterface:IWebcamPlatformHelper, isMjpegCandidate:bool=False) -> None:
        self.Logger = logger
        self.WebcamPlatformHelperInterface = webcamPlatformHelperInterface
        self.IsMjpegCandidate = isMjpegCandidate
        self.RetryAfterSec = 0.0
        self.Type = QuickCamStreamTypes.JMPEG if isMjpegCandidate else QuickCam.GetStreamTypeFromUrl(url)
        self.Url = url
        self.Lock = threading.Lock()
        self.ImageReady = threading.Event()
        self.IsCaptureThreadRunning = False
        self.CurrentImage:BufferOrNone = None
        self.ImageCounter = 0 # Used to monitor stalls
        self.CaptureThreadGeneration = 0
        self.LastImageRequestTimeSec:float = 0.0
        self.ImageStreamCallbacks:List[Callable[[Buffer], None]] = []
        self.ImageStreamCallbackLock = threading.Lock()


    # Given a URL, this function returns the quick cam type that will be used and if it's supported.
    @staticmethod
    def GetStreamTypeFromUrl(url:Optional[str]) -> QuickCamStreamTypes:
        # Ensure there's something to parse
        if url is None or len(url) == 0:
            return QuickCamStreamTypes.NotSupported
        url = url.lower()
        # Check if the URL is RTSP
        if url.startswith("rtsps://") or url.startswith("rtsp://"):
            return QuickCamStreamTypes.RTSP
        # If the URL is a websocket. We will assume it's the Bambu websocket protocol if so.
        if url.startswith("ws://") or url.startswith("wss://"):
            return QuickCamStreamTypes.WebSocket
        # This is a protocol handler we use internally to indicate a stream is a JMPEG stream.
        if url.startswith(QuickCam.JMPEGProtocol) or url.startswith(QuickCam.JMPEGProtocolSecure):
            return QuickCamStreamTypes.JMPEG
        # Look for common jmpeg indicators to detect jmpeg streams.
        # If we can be confident this is a jmpeg stream, it's better for us to handle it via QuickCam than falling back to a raw http stream.
        if url.find("action=stream") != -1 or url.find(QuickCamManager.c_JMpegExtension) != -1:
            return QuickCamStreamTypes.JMPEG
        return QuickCamStreamTypes.NotSupported


    # Tries to get the current image from the printer and returns it as a raw jpeg.
    # This will return None if it fails.
    def GetCurrentImage(self) -> BufferOrNone:
        # Set the last time someone requested an image.
        self.LastImageRequestTimeSec = time.time()

        # If there is a current image, return it.
        img = self.CurrentImage
        if img is not None:
            return img

        # Only one short attempt for an inferred endpoint. The existing capture thread
        # verifies the first frame, then continues on the same connection for all viewers.
        if self.IsMjpegCandidate:
            self._ensureCaptureThreadRunning()
            self.ImageReady.wait(3.0)
            return self.CurrentImage

        # We will try to kick the thread twice, just incase it was in the middle of cleaning
        # up when we called _ensureCaptureThreadRunning the first time.
        kickAttempt = 0
        while kickAttempt < 2:
            kickAttempt += 1
            self._ensureCaptureThreadRunning()
            # For the timeout, we want to make it quite long. The reason is a lot of things depend on this snapshot
            # like Gadget, Notification images, the stream capture system, and more.
            # Some printers can take a long time to get the socket ready and working, so we want to give them
            # a lot of time. It's better to have a longer delay than get no snapshot.
            # Since we loop twice, this will be a 8 second delay max.
            self.ImageReady.wait(4)
            if self.CurrentImage is not None:
                return self.CurrentImage
        return self.CurrentImage


    # Used to attach a new stream handler to receive callbacks when an image is ready.
    # Note a call to detach must be called as well!
    def AttachImageStreamCallback(self, callback:Callable[[Buffer], None]) -> None:
        # Add our callback to the list.
        with self.ImageStreamCallbackLock:
            self.ImageStreamCallbacks.append(callback)

        # Ensure that the capture thread is running.
        self._ensureCaptureThreadRunning()


    # Used to detach a new stream handler to receive callbacks when an image is ready.
    def DetachImageStreamCallback(self, callback:Callable[[Buffer], None]):
        # Remove our callback.
        with self.ImageStreamCallbackLock:
            if callback in self.ImageStreamCallbacks:
                self.ImageStreamCallbacks.remove(callback)


    # Called when there's a new image from the capture thread.
    def _SetNewImage(self, img:Buffer) -> None:
        # Set the new image.
        self.CurrentImage = img
        self.ImageCounter += 1
        # Release anyone waiting on it.
        self.ImageReady.set()
        # Fire the callbacks, if there are any.
        with self.ImageStreamCallbackLock:
            if len(self.ImageStreamCallbacks) > 0:
                # Update the last image request time to ensure the stream keeps going.
                self.LastImageRequestTimeSec = time.time()
                for callback in self.ImageStreamCallbacks:
                    callback(self.CurrentImage)


    # Call to make sure the capture thread is running.
    def _ensureCaptureThreadRunning(self) -> None:
        with self.Lock:
            if self.IsCaptureThreadRunning:
                return
            if self.IsMjpegCandidate:
                if time.monotonic() < self.RetryAfterSec:
                    return
                self.ImageReady.clear()
            self.Logger.info("QuickCam capture thread starting.")
            self.IsCaptureThreadRunning = True
            self.CaptureThreadGeneration += 1
            captureThreadGeneration = self.CaptureThreadGeneration
            t = threading.Thread(target=self._captureThread, args=(captureThreadGeneration, ), name=f"QuickCamCaptureThread-{self.Type}")
            t.daemon = True
            t.start()
            # We only use this thread for jmpeg right now, since it's the only one that can stall and we can do something about (for Elegoo)
            if self.Type == QuickCamStreamTypes.JMPEG and not self.IsMjpegCandidate:
                m = threading.Thread(target=self._stallMonitor, args=(captureThreadGeneration, ), name=f"QuickCamCaptureThread-StallMonitor-{self.Type}")
                m.daemon = True
                m.start()


    # Does the image image capture work.
    def _captureThread(self, captureThreadGeneration:int) -> None:
        try:
            # We allow a few attempts, so if there are any connection issues or errors we buffer them out.
            # This is really helpful for ffmpeg and for the Elegoo OS webcam server, which can be flaky.
            attempts = 0
            while attempts < 5:
                attempts += 1

                # Some systems don't lke a single stream to be too long.
                # If this time is set, we will abort the connection after this amount of time.
                # But we will auto reconnect, so any clients streaming won't even know, beyond a small delay in the image stream.
                maxSingleStreamTimeSec = None

                # Create the camera implementation we need for this device.
                camImpl = None
                if self.Type == QuickCamStreamTypes.RTSP:
                    self.Logger.debug("QuickCam capture thread started for RTSP. %s", self.Url)
                    camImpl = QuickCam_RTSP(self.Logger)
                elif self.Type == QuickCamStreamTypes.WebSocket:
                    self.Logger.debug("QuickCam capture thread started for Websocket. %s", self.Url)
                    camImpl = QuickCam_WebSocket(self.Logger)
                elif self.Type == QuickCamStreamTypes.JMPEG:
                    self.Logger.debug("QuickCam capture thread started for JMPEG.")
                    camImpl = QuickCam_Jmpeg(self.Logger, self.IsMjpegCandidate)
                    # The elegoo webcam server doesn't like us to stream too long, so set a short-ish max time
                    # remember the client streams will not be effected, there will only be a small gap in the stream images.
                    if not self.IsMjpegCandidate:
                        maxSingleStreamTimeSec = 30
                else:
                    self.Logger.error("Quick cam tried to start a capture thread with an unsupported type. "+self.Url)
                    return

                # Wrap the usage into a with, so the connection is always cleaned up
                with camImpl:
                    try:
                        # Tell the platform we are starting the stream.
                        self.WebcamPlatformHelperInterface.OnQuickCamStreamStart(self.Url)

                        # Connect to the server.
                        connectionStartSec = time.time()
                        camImpl.Connect(self.Url)

                        # Begin the capture loop.
                        while True:
                            # Get the next image buffer.
                            # This can return None, which means we should just check the time and spin.
                            img = camImpl.GetImage()

                            # Check if we are done running
                            if time.time() - self.LastImageRequestTimeSec > QuickCam.c_CaptureThreadTimeoutSec:
                                # We are past our max time between image requests, ask the platform if we should keep running or not.
                                # The decision is platform specific, but usually if a print is running we want to keep this stream alive for lower latency snapshots.
                                if self.WebcamPlatformHelperInterface.ShouldQuickCamStreamKeepRunning() is False:
                                    return
                                # If we don't want to be done, set the last image request time to now, so we don't constantly query the platform.
                                self.LastImageRequestTimeSec = time.time()

                            # Set the image if we got one.
                            if img is not None:
                                self._SetNewImage(img)
                                # If we got an image, we are connected, so reset the connection attempts.
                                attempts = 0

                            # Check if we have hit the max single connection limit, and if we need to reconnect.
                            if maxSingleStreamTimeSec is not None and time.time() - connectionStartSec > maxSingleStreamTimeSec:
                                self.Logger.debug("QuickCam capture thread hit the max single stream time. Ending this connect to start a new one...")
                                break

                    except Exception as e:
                        if self.IsMjpegCandidate and self.CurrentImage is None:
                            # A go2rtc-compatible service may only expose stills. Avoid
                            # repeated probes, but allow transient failures to recover.
                            status = camImpl.HttpResult.StatusCode if isinstance(camImpl, QuickCam_Jmpeg) and camImpl.HttpResult is not None else None
                            self.RetryAfterSec = time.monotonic() + (600 if status in (404, 405, 501) else 30)
                            self.Logger.debug("Optional MJPEG stream unavailable (HTTP %s, %s).", status, type(e).__name__)
                            return
                        # We have seen times where random errors are returned, like on boot or if the stream is opened too soon after closing.
                        # This exception block is designed to eat any connection or buffer parsing errors, eat them, and try again.
                        self.Logger.warning("Exception in QuickCam capture thread. "+str(e))
                        time.sleep(1)
        except Exception as e:
            Sentry.OnException("Exception in QuickCam capture thread. ", e)
        finally:
            # Clear this generation's image before another capture can start.
            with self.Lock:
                if self.CaptureThreadGeneration == captureThreadGeneration:
                    self.CurrentImage = None
                    if self.IsMjpegCandidate:
                        # Wake any viewers waiting on an unsupported stream immediately.
                        self.ImageReady.set()
                    else:
                        self.ImageReady.clear()
                    self.IsCaptureThreadRunning = False
            self.Logger.info("QuickCam capture thread exit.")


    def _isCaptureThreadGenerationRunning(self, captureThreadGeneration:int) -> bool:
        with self.Lock:
            return self.IsCaptureThreadRunning and self.CaptureThreadGeneration == captureThreadGeneration


    def _stallMonitor(self, captureThreadGeneration:int) -> None:
        # Keep running while the capture thread is running.
        while self._isCaptureThreadGenerationRunning(captureThreadGeneration):
            try:
                # We loop here so that we don't keep making the exception block
                # Set the last counter here so if something throws we still get current values.
                lastImageCounter = self.ImageCounter
                while self._isCaptureThreadGenerationRunning(captureThreadGeneration):
                    # Sleep for a bit until we want to check for a stall.
                    time.sleep(QuickCam.c_StallMonitorThreadCheckIntervalSec)

                    # Ensure we are still running.
                    if self._isCaptureThreadGenerationRunning(captureThreadGeneration) is False:
                        return

                    # Check if the image counter hasn't changed.
                    if self.ImageCounter == lastImageCounter:
                        self.Logger.debug("QuickCam capture thread stalled.")
                        # Report the stall.
                        self.WebcamPlatformHelperInterface.OnQuickCamStreamStall(self.Url)

                    # Update the counter.
                    lastImageCounter = self.ImageCounter
            except Exception as e:
                Sentry.OnException("Exception in QuickCam stall monitor thread. ", e)


    # Given a URL in the protocol://username:password@example.com/ format, returns the username and password
    # This will always return the URL. If a username and password were found, the will be removed.
    # This will return the username and password if found, otherwise None
    @staticmethod
    def ParseOurUsernameAndPasswordFromUrlIfExists(url:str) -> Tuple[str, Optional[str], Optional[str]]:
        # Parse the username and password from the URL if it exists.
        userName = None
        password = None
        protocolEnd = url.find("://")
        if protocolEnd != -1:
            authStart = protocolEnd + 3
            authEnd = url.find("/", authStart)
            if authEnd == -1:
                authEnd = len(url)
            hostnameAndPath = url[authStart:authEnd]
            atSign = hostnameAndPath.rfind("@")
            if atSign != -1:
                userNameAndPassword = hostnameAndPath[:atSign]
                separator = userNameAndPassword.find(":")
                if separator != -1:
                    userName = userNameAndPassword[:separator]
                    password = userNameAndPassword[separator+1:]
                else:
                    userName = userNameAndPassword
                url = url[:authStart] + hostnameAndPath[atSign+1:] + url[authEnd:]
        return url, userName, password


# Implements the websocket camera version for the P1 and A1 series printers.
class QuickCam_WebSocket:

    def __init__(self, logger:logging.Logger):
        self.Logger = logger
        self.Socket:socket.socket = None #pyright: ignore[reportAttributeAccessIssue]
        self.SslSocket:ssl.SSLSocket = None #pyright: ignore[reportAttributeAccessIssue]

        # Image getting stuff
        self.ImageBuffer = bytearray()
        self.ImageBytesRead = 0
        self.ExpectedImageSize = 0
        self.HeaderBuffer = bytearray(16)
        self.HeaderBytesRead = 0
        self.JpegStartSequence = b"\xff\xd8\xff\xe0"
        self.JpegEndSequence = b"\xff\xd9"


    # ~~ Interface Function ~~
    # Connects to the server.
    # This will throw an exception if it fails.
    def Connect(self, url:str) -> None:

        # Parse the username and password from the URL if it exists.
        # This will always return the URL, striped of the username and password if found.
        (url, userName, password) = QuickCam.ParseOurUsernameAndPasswordFromUrlIfExists(url)

        # Build the auth packet if needed
        authData = None
        if userName is not None and password is not None:
            authData = bytearray()
            authData += struct.pack("<IIII", 0x40, 0x3000, 0, 0)
            authData += userName.encode("ascii")[:32].ljust(32, b"\0")
            authData += password.encode("ascii")[:32].ljust(32, b"\0")

        # Setup the SSL context to not verify the cert or check the hostname.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        # Parse just the hostname from the url.
        parts = urlsplit(url)
        hostname = parts.hostname or url
        port = 80
        if parts.port is not None:
            port = parts.port

        # Create the socket connect and wrap it in SSL.
        self.Socket = socket.create_connection((hostname, port), 5.0)
        self.SslSocket = ctx.wrap_socket(self.Socket, server_hostname=hostname)

        # Send the auth packet
        if authData is not None:
            self.SslSocket.sendall(authData)


    # ~~ Interface Function ~~
    # Gets an image from the server. This should block until an image is ready.
    # This can return None to indicate there's no image but the connection is still good, this allows the host to check if we should still be running.
    # To indicate connection is closed or needs to be closed, this should throw.
    def GetImage(self) -> Buffer:
        # Read from the socket
        while True:
            # We have seen this receive fail with SSLWantReadError when the socket if valid and there's more to read. In that case, keep the current socket going and try again.
            try:
                # We will read either the 16 byte header that starts every image or we will read the remainder of the current image.
                if self.ExpectedImageSize == 0:
                    readSize = len(self.HeaderBuffer) - self.HeaderBytesRead
                    bytesRead = StreamReadHelper.RecvInto(self.SslSocket, self.HeaderBuffer, self.HeaderBytesRead, readSize)
                else:
                    readSize = self.ExpectedImageSize - self.ImageBytesRead
                    bytesRead = StreamReadHelper.RecvInto(self.SslSocket, self.ImageBuffer, self.ImageBytesRead, readSize)
            except ssl.SSLWantReadError:
                time.sleep(1)
                continue

            # If the expected image size is 0, then this is the first read of 16 bytes for the header.
            if self.ExpectedImageSize == 0:
                if bytesRead == 0:
                    raise Exception("QuickCam capture thread got an empty header payload.")
                self.HeaderBytesRead += bytesRead
                if self.HeaderBytesRead < len(self.HeaderBuffer):
                    continue
                self.ExpectedImageSize = int.from_bytes(self.HeaderBuffer[0:3], byteorder='little')
                if self.ExpectedImageSize <= 0 or self.ExpectedImageSize > WebcamUtil.c_MaxSnapshotFrameSizeBytes:
                    raise Exception(f"QuickCam refused image size {self.ExpectedImageSize}; max is {WebcamUtil.c_MaxSnapshotFrameSizeBytes}")
                self.ImageBuffer = bytearray(self.ExpectedImageSize)
                self.ImageBytesRead = 0
                self.HeaderBytesRead = 0
            # Otherwise, we are building an image
            else:
                if bytesRead == 0:
                    raise Exception("QuickCam capture thread got an empty image payload.")
                self.ImageBytesRead += bytesRead

                # Check if the image is done.
                if self.ImageBytesRead == self.ExpectedImageSize:
                    # We have the full image. Sanity check the jpeg start and end bytes exist.
                    if self.ImageBuffer.startswith(self.JpegStartSequence) is False:
                        raise Exception("QuickCam got an image of the expected size, but we failed to find the jpeg start sequence.")
                    elif self.ImageBuffer.endswith(self.JpegEndSequence) is False:
                        raise Exception("QuickCam got an image of the expected size, but we failed to find the jpeg end sequence.")
                    self.ExpectedImageSize = 0
                    buffer = Buffer(self.ImageBuffer)
                    self.ImageBuffer = bytearray()
                    self.ImageBytesRead = 0
                    return buffer
                # Sanity check we didn't get misaligned from the stream.
                elif self.ImageBytesRead > self.ExpectedImageSize:
                    raise Exception(f"QuickCam was building an image expected to be {self.ExpectedImageSize} but ended up with a buffer that was {self.ImageBuffer}")


    # Allows us to using the with: scope.
    def __enter__(self):
        return self


    # Allows us to using the with: scope.
    # Must not throw!
    def __exit__(self, t:Any, v:Any, tb:Any):
        # Close in the opposite order they were opened.
        try:
            if self.SslSocket is not None:
                self.SslSocket.__exit__(t, v, tb)
        except Exception:
            pass
        try:
            if self.Socket is not None:
                self.Socket.__exit__(t, v, tb)
        except Exception:
            pass


# Implements the websocket camera for any jmpeg URL.
class QuickCam_Jmpeg:

    def __init__(self, logger:logging.Logger, isCandidate:bool=False):
        self.Logger = logger
        self.IsCandidate = isCandidate
        self.HttpResult:HttpResultOrNone = None #pyright: ignore[reportAttributeAccessIssue]
        self.IsFirstImagePull = True
        self.JpegHeaderFixMode = WebcamUtil.c_JpegHeaderFixModeUnknown
        self.JpegHeaderFixApp0IdentifierStart = 0


    # ~~ Interface Function ~~
    # Connects to the server.
    # This will throw an exception if it fails.
    def Connect(self, url:str) -> None:
        if self.IsCandidate:
            self.HttpResult = WebcamUtil.OpenCameraEndpoint(url, timeoutSec=2.0)
            return
        # We don't need to worry about parsing a user name and password, because we will just keep it in the normal URL.
        # We support both http and https, so we will just replace the jmpeg:// with http:// or https://.
        url = url.replace("jmpeg://", "http://")
        url = url.replace("jmpegs://", "https://")
        self.HttpResult = OctoHttpRequest.MakeHttpCall(self.Logger, url, OctoHttpRequest.GetPathType(url), "GET", {}, allowRedirects=True)


    # ~~ Interface Function ~~
    # Gets an image from the server. This should block until an image is ready.
    # This can return None to indicate there's no image but the connection is still good, this allows the host to check if we should still be running.
    # To indicate connection is closed or needs to be closed, this should throw.
    def GetImage(self) -> Buffer:

        # Ensure we have a valid result
        if self.HttpResult is None:
            raise Exception("QuickCam_Jmpeg failed to make the http request.")
        if self.HttpResult.StatusCode != 200:
            raise Exception(f"QuickCam_Jmpeg failed to get a valid OctoHttpRequest result. Status code: {self.HttpResult.StatusCode}")

        # Try to get an image from the stream using the common logic.
        boundary = None
        if self.IsCandidate and self.IsFirstImagePull:
            header = Message()
            header["Content-Type"] = self.HttpResult.Headers.get("Content-Type", "")
            value = header.get_boundary()
            if header.get_content_type() != "multipart/x-mixed-replace" or not value:
                raise ValueError("Expected an MJPEG stream with a boundary.")
            boundary = value.encode("ascii")
        result = WebcamUtil.GetSnapshotFromStream(self.Logger, self.HttpResult, validateMultiStreamHeader=self.IsFirstImagePull, expectedBoundary=boundary)
        if result is None:
            raise Exception("QuickCam_Jmpeg failed to get an image from the stream.")
        if self.IsCandidate and self.IsFirstImagePull:
            # Some servers answer 200 even when they have no MJPEG producer.
            if result.ContentType.lower().partition(";")[0].strip() != "image/jpeg" or not WebcamUtil.HasJpegMarkers(result.ImageBuffer):
                raise ValueError("Expected a JPEG frame.")
        self.IsFirstImagePull = False

        # We must use the ensure jpeg header info function to ensure the image is a valid jpeg.
        # We know, for example, the Elegoo OS webcam server doesn't send the jpeg header info properly.
        if self.JpegHeaderFixMode == WebcamUtil.c_JpegHeaderFixModeUnknown:
            jpegHeaderInfoResult = WebcamUtil.EnsureJpegHeaderInfoWithDetails(self.Logger, result.ImageBuffer)
            self.JpegHeaderFixMode = jpegHeaderInfoResult.FixMode
            self.JpegHeaderFixApp0IdentifierStart = jpegHeaderInfoResult.App0IdentifierStart
            return jpegHeaderInfoResult.ImageBuffer
        return WebcamUtil.ApplyCachedJpegHeaderInfo(self.Logger, result.ImageBuffer, self.JpegHeaderFixMode, self.JpegHeaderFixApp0IdentifierStart)


    # Allows us to using the with: scope.
    def __enter__(self):
        return self


    # Allows us to using the with: scope.
    # Must not throw!
    def __exit__(self, t:Any, v:Any, tb:Any):
        try:
            if self.HttpResult is not None:
                self.HttpResult.__exit__(t, v, tb)
        except Exception:
            pass


# Implements the websocket camera version for the X1 series printers.
class QuickCam_RTSP:

    # How long we will wait for data on each read before timing out.
    c_ReadTimeoutSec = 5.0

    # Keep stdout reads bounded; the previous huge read size can allocate large buffers in the Python IO layer.
    c_StdoutReadSizeBytes = 64 * 1024

    # We need enough room for larger JPEG frames when stdout arrives in multiple reads.
    c_MaxPendingImageBufferBytes = 2 * 1024 * 1024

    # Adds a ton of logging useful for debugging.
    c_DebugLogging = False


    def __init__(self, logger:logging.Logger):
        self.Logger = logger
        self.Process:subprocess.Popen = None #pyright: ignore[reportAttributeAccessIssue]

        # Image getting stuff
        self.Buffer:Optional[bytearray] = None
        self.SearchedIndex = 0
        self.JpegStartSequence = b"\xff\xd8\xff\xfe\x00\x10"
        self.JpegStartSequenceLen = len(self.JpegStartSequence)
        self.JpegEndSequence = b"\xff\xd9"
        self.PipeSelect = selectors.DefaultSelector()
        self.StdoutFd = -1
        self.TimeSinceLastImg = time.time()

        # Std Error logic
        self.StdErrBuffer = ""
        self.ErrorReaderThread:threading.Thread = None #pyright: ignore[reportAttributeAccessIssue]
        self.ErrorReaderThreadRunning = True


    # ~~ Interface Function ~~
    # Connects to the server.
    # This will throw an exception if it fails.
    def Connect(self, url:str) -> None:

        # We set the logging level of ffmpeg depending on our logging level
        # The logs are written to stderr even if they aren't errors, which is nice, so
        # we can capture them on timeouts.
        logLevel = "trace" if self.Logger.isEnabledFor(logging.DEBUG) else "warning"

        # For FPS, we have found that we can stream and transcode the X1 rtsp stream at a smooth 15 fps on a Pi 4.
        # But for other RTSP streams like Wzye bridge cams, it's more intensive and we need to drop to 10 fps.
        # If we don't drop the FPS, the stream will fall behind.
        fps = 10
        if url.find("bblp:") != -1:
            fps = 15

        # For auth, if there's a username and password it will already be in the URL in the http:// basic auth style,
        # So there's nothing else we need to do.

        # Use a default value of 0, so both TCP and UDP can be used.
        rtspTransport = os.environ.get("OCTO_QUICKCAM_RTSP_TRANSPORT", "0")

        # Notes
        #   We use the default jpeg image quality, for the same FPS reasons above.
        # pylint: disable=consider-using-with # We handle this on our own.
        self.Process = subprocess.Popen(["ffmpeg",
                    "-hide_banner",
                    "-y",
                    "-loglevel", logLevel,
                    "-rtsp_transport", rtspTransport,
                    "-use_wallclock_as_timestamps", "1",
                    "-i", url,
                    "-filter:v", f"fps={fps}",
                    "-movflags", "+faststart",
                    "-f", "image2pipe", "-"
                    ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        # pylint: disable=no-member # Linux only
        stdout = self.Process.stdout #pyright: ignore[reportUnknownMemberType]
        if stdout is None:
            raise Exception("QuickCam_RTSP failed to start ffmpeg process. No stdout pipe.")
        self.StdoutFd = stdout.fileno()
        os.set_blocking(self.StdoutFd, False)
        self.PipeSelect.register(stdout, selectors.EVENT_READ)

        # Since we setup the stderr pipe, we must read from it. If it fills it's buffer it will block the ffmpeg process.
        self.ErrorReaderThread = threading.Thread(target=self._ErrorReader, name="QuickCamRtspErrorReader", daemon=True)
        self.ErrorReaderThread.start()

        if QuickCam_RTSP.c_DebugLogging:
            self.Logger.debug("Ffmpeg process started.")


    def _Read(self) -> Optional[bytes]:
        try:
            return os.read(self.StdoutFd, QuickCam_RTSP.c_StdoutReadSizeBytes)
        except BlockingIOError:
            return None


    # ~~ Interface Function ~~
    # Gets an image from the server. This should block until an image is ready.
    # This can return None to indicate there's no image but the connection is still good, this allows the host to check if we should still be running.
    # To indicate connection is closed or needs to be closed, this should throw.
    def GetImage(self) -> Buffer:
        stdout = self.Process.stdout #pyright: ignore[reportUnknownMemberType]
        if stdout is None:
            raise Exception("QuickCam_RTSP failed to start ffmpeg process. No stdout pipe.")

        while True:
            # Wait on the pipe, which will signal us when there's data to be read.
            # We timeout after 5 seconds, which is plenty of time for the stream to be ready.
            self.PipeSelect.select(QuickCam_RTSP.c_ReadTimeoutSec)

            # Read a bounded chunk from stdout. If more data is ready, select will return immediately on the next loop.
            buffer = self._Read()

            # Check for a timeout. This can happen because the select timeout, or it's been too long since we got an image parsed.
            # This usually means that ffmpeg has died or is not running correctly.
            if self.Process.poll() is not None or (time.time() - self.TimeSinceLastImg) > QuickCam_RTSP.c_ReadTimeoutSec: #pyright: ignore[reportUnknownMemberType]
                if self.StdErrBuffer is None or len(self.StdErrBuffer) == 0: #pyright: ignore[reportUnknownMemberType]
                    self.StdErrBuffer = "<None>"
                raise Exception(f"Ffmpeg read timeout. ffmpeg output:\n{self.StdErrBuffer}") #pyright: ignore[reportUnknownMemberType]

            # If we get an empty buffer, we just need to wait for more.
            if buffer is None or len(buffer) == 0:
                if QuickCam_RTSP.c_DebugLogging:
                    self.Logger.debug("RTSP read empty buffer from stdin.")
                continue

            # If there's no pending buffered data do a quick exit if we were able to read the entire buffer in our first read.
            # If the full buffer is only one jpeg images, we don't need to do any scanning and can just return it.
            if self.Buffer is None:
                if self._CheckIfFullJpeg(buffer):
                    self._ResetLocalBuffer(True)
                    if QuickCam_RTSP.c_DebugLogging:
                        self.Logger.debug("RTSP fast path image received.")
                    return Buffer(buffer)

            # Append this buffer to the current pending buffer.
            if self.Buffer is None:
                self.Buffer = bytearray(buffer)
            else:
                self.Buffer.extend(buffer)

            # Ensure the buffer is long enough to check.
            buffLen = len(self.Buffer)
            if buffLen <= self.JpegStartSequenceLen:
                continue

            # Check if the buffer is a full image now
            if self._CheckIfFullJpeg(self.Buffer):
                img = self.Buffer
                self._ResetLocalBuffer(True)
                if QuickCam_RTSP.c_DebugLogging:
                    self.Logger.debug("RTSP second quick path image received.")
                return Buffer(img)

            # Scan the buffer for the jpeg end sequence.
            newImageStart = self.Buffer.find(self.JpegEndSequence, self.SearchedIndex)
            if newImageStart != -1:
                newImageStart += len(self.JpegEndSequence)
            else:
                self.SearchedIndex = max(0, buffLen - len(self.JpegEndSequence) + 1)

            # See if we found a complete image.
            if newImageStart != -1:
                # Get the image and check it's a full image.
                imgBuffer = self.Buffer[:newImageStart]
                if self._CheckIfFullJpeg(imgBuffer) is False:
                    # If we don't have a correct buffer, we got off in out counting.
                    # So reset the buffer and continue. Note after we reset the buffer, we might
                    # hit this, since we could have a partial image in the Buffer
                    self._ResetLocalBuffer()
                    if QuickCam_RTSP.c_DebugLogging:
                        self.Logger.debug("RTSP we found a jpeg end sequence, but the buffer didn't start with a jpeg start sequence.")
                    continue
                # Take the image off the buffer.
                self.Buffer = self.Buffer[newImageStart:]
                self.SearchedIndex = 0
                self.TimeSinceLastImg = time.time()
                # Ensure the buffer isn't too long.
                self._ResetLocalBufferIfOverLimit()
                if QuickCam_RTSP.c_DebugLogging:
                    self.Logger.debug("RTSP slow path image received.")
                return Buffer(imgBuffer)

            # If we didn't find anything, check the limit.
            if QuickCam_RTSP.c_DebugLogging:
                self.Logger.debug("We got a new buffer with no image match.")
            self._ResetLocalBufferIfOverLimit()


    def _ResetLocalBufferIfOverLimit(self) -> None:
        # A normal image is around 37,000, so if the buffer is too long, reset it so
        # we can try to recover the buffer.
        if self.Buffer is not None and len(self.Buffer) > QuickCam_RTSP.c_MaxPendingImageBufferBytes:
            self.Logger.info("Quick cam rtsp buffer reset. This means we are running behind.")
            self._ResetLocalBuffer()


    def _ResetLocalBuffer(self, hasNewImage:bool = False) -> None:
        self.SearchedIndex = 0
        self.Buffer = None
        if hasNewImage:
            self.TimeSinceLastImg = time.time()


    # Reads the error stream from ffmpeg.
    # Since we pipe the images via stdout, stderr will have all of the logs, not just errors.
    def _ErrorReader(self):
        while self.ErrorReaderThreadRunning:
            try:
                # Use a selector, so we only wake up when there's data to be read.
                with selectors.DefaultSelector() as selector:
                    stderr = self.Process.stderr #pyright: ignore[reportUnknownMemberType]
                    if stderr is None:
                        raise Exception("QuickCam_RTSP failed to start ffmpeg process. No stderr pipe.")
                    selector.register(stderr, selectors.EVENT_READ)
                    while self.ErrorReaderThreadRunning:
                        # Wait for data to be read.
                        # We can wait on this forever, because when the processes closes, the pipe will close, and that will release the select call.
                        selector.select()

                        # Check that we aren't shutting down.
                        if self.ErrorReaderThreadRunning is False:
                            return

                        # Read the data.
                        buffer = stderr.read(10000)
                        if buffer is not None and len(buffer) > 0:
                            # Append to the log
                            self.StdErrBuffer += buffer.decode("utf-8") #pyright: ignore[reportUnknownMemberType]
                            # Have some sanity limit
                            if len(self.StdErrBuffer) > 100000: #pyright: ignore[reportUnknownMemberType]
                                self.StdErrBuffer = self.StdErrBuffer[-100000:] #pyright: ignore[reportUnknownMemberType]

            except Exception as e:
                # Only report if we are still supposed to be running, since tearing down the process will
                # make the pipe reads and selector registration throw.
                if self.ErrorReaderThreadRunning:
                    Sentry.OnException("RTSP error reader thread failed.", e)
                # If the pipe is broken (like the process died) the loop will throw instantly on every pass,
                # so we must sleep to prevent spinning at full CPU until the thread is asked to stop.
                time.sleep(1)


    # Checks if the buffer is only one image, from start to end.
    def _CheckIfFullJpeg(self, buffer:ByteLike) -> bool:
        if buffer is None or len(buffer) <= self.JpegStartSequenceLen:
            return False
        if buffer.startswith(self.JpegStartSequence) is False:
            return False
        if buffer.endswith(self.JpegEndSequence) is False:
            return False
        return True


    # Allows us to using the with: scope.
    def __enter__(self):
        return self


    # Allows us to using the with: scope.
    # Must not throw!
    def __exit__(self, t:Any, v:Any, tb:Any):
        # Close the error reader thread.
        # Killing the process will cause the error reader thread to exit.
        self.ErrorReaderThreadRunning = False

        # First, we want to try to gracefully kill ffmpeg. That way it has time to tell the rtsp server it's
        # going away and clean up.
        try:
            if self.Process is not None: #pyright: ignore[reportUnknownMemberType]
                # Send sig int to emulate a ctl+c
                self.Process.send_signal(signal.SIGINT) #pyright: ignore[reportUnknownMemberType]

                # Use communicate which will wait for the process to end and read it's final output.
                # We also try to issue the q terminal command to exit, just incase the ffmpeg needs it.
                # Give ffmpeg a good amount of time to exit, so ideally it gracefully exits. (usually this is really quick)
                _, stderr =self.Process.communicate("q\r\n".encode("utf-8"), timeout=10.0) #pyright: ignore[reportUnknownMemberType]

                # Report what happened.
                # For some reason communicate will eat the output instead of it being sent to our reader above, so we just print it here as well.
                if stderr is None:
                    stderr = b""
                stderr = stderr.decode("utf-8") #pyright: ignore[reportUnknownMemberType]
                self.Logger.debug("ffmpeg gracefully killed. Remaining ffmpeg output:\n%s", stderr)
        except Exception as e:
            self.Logger.warning(f"Exception when trying to gracefully kill ffmpeg. {e}")

        # Close in the opposite order they were opened.
        try:
            if self.PipeSelect is not None:
                self.PipeSelect.close()
        except Exception:
            pass

        # Ensure the process is killed
        try:
            if self.Process is not None: #pyright: ignore[reportUnknownMemberType]
                self.Process.kill() #pyright: ignore[reportUnknownMemberType]
        except Exception:
            pass

        # And then call exit to cleanup all of the pipes and process handles.
        try:
            if self.Process is not None: #pyright: ignore[reportUnknownMemberType]
                self.Process.__exit__(t, v, tb) #pyright: ignore[reportUnknownMemberType]
        except Exception:
            pass
