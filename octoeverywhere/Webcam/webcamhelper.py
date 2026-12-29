import os
import json
import logging
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from ..sentry import Sentry
from .go2rtc import Go2Rtc
from .webcamutil import WebcamUtil
from .quickcam import QuickCamManager
from ..octohttprequest import OctoHttpRequest
from ..interfaces import IWebcamPlatformHelper
from .webcamsettingitem import WebcamSettingItem
from ..httpresult import HttpResult, HttpResultOrNone
from ..httpheaderpolicy import HttpHeaderPolicy
from ..WebStream.uploadbody import UploadBody

from ..Proto.HttpInitialContext import HttpInitialContext


# The point of this class is to abstract the logic that needs to be done to reliably get a webcam snapshot and stream from many types of
# printer setups. The main entry point is GetSnapshot() which will try a number of ways to get a snapshot from whatever camera system is
# setup. This includes USB based cameras, external IP based cameras, and OctoPrint instances that don't have a snapshot URL defined.
class WebcamHelper:

    # These are the headers Oracle will add to indicate a snapshot or webcam stream request.
    # These can't really change since old plugins use them.
    c_OracleSnapshotHeaderKey = "oe-snapshot"         # The existence of this header with any value will be handled as a snapshot request.
    c_OracleStreamHeaderKey = "oe-webcamstream"       # The existence of this header with any value will be handled as a stream request.
    c_OracleWebcamIndexHeaderKey = "oe-webcam-index"  # The existence and value of this header will determine the webcam index.

    # If no other index is specified, 0 is the default webcam index.
    # This assumption is also made in the service and website, so it can't change.
    c_DefaultWebcamIndex = 0

    # A header we apply to all snapshot and webcam streams so the client can get the correct transforms the user has setup.
    c_OeWebcamTransformHeaderKey = "x-oe-webcam-transform"

    # Logic for a static singleton
    _Instance:"WebcamHelper" = None #pyright: ignore[reportAssignmentType]


    @staticmethod
    def Init(logger:logging.Logger, webcamPlatformHelperInterface:IWebcamPlatformHelper, pluginDataFolderPath:str) -> None:
        WebcamHelper._Instance = WebcamHelper(logger, webcamPlatformHelperInterface, pluginDataFolderPath)
        QuickCamManager.Init(logger, webcamPlatformHelperInterface)


    @staticmethod
    def Get() -> "WebcamHelper":
        return WebcamHelper._Instance


    def __init__(self, logger:logging.Logger, webcamPlatformHelperInterface:IWebcamPlatformHelper, pluginDataFolderPath:str):
        self.Logger = logger
        self.WebcamPlatformHelperInterface = webcamPlatformHelperInterface

        # Init local webcam settings stuffs.
        self.SettingsFilePath = os.path.join(pluginDataFolderPath, "webcam-settings.json")
        self.DefaultCameraName:Optional[str] = None
        self.LocalPluginWebcamSettingsObjects:List[WebcamSettingItem] = []
        self._LoadPluginWebcamSettings()


    # Returns if flip H is set in the settings.
    def GetWebcamFlipH(self, cameraIndex:Optional[int]=None) -> Optional[bool]:
        obj = self._GetWebcamSettingObj(cameraIndex)
        if obj is None:
            return None
        return obj.FlipH


    # Returns if flip V is set in the settings.
    def GetWebcamFlipV(self, cameraIndex:Optional[int]=None) -> Optional[bool]:
        obj = self._GetWebcamSettingObj(cameraIndex)
        if obj is None:
            return None
        return obj.FlipV


    # Returns if rotate 90 is set in the settings.
    def GetWebcamRotation(self, cameraIndex:Optional[int]=None) -> Optional[int]:
        obj = self._GetWebcamSettingObj(cameraIndex)
        if obj is None:
            return None
        return obj.Rotation


    # Given a set of request headers, this determine if this is a special Oracle call indicating it's a snapshot or webcam stream.
    def IsSnapshotOrWebcamStreamOracleRequest(self, requestHeadersDict:Dict[str, str]) -> bool:
        return self.IsSnapshotOracleRequest(requestHeadersDict) or self.IsWebcamStreamOracleRequest(requestHeadersDict)


    # Check if the special header is set, indicating this is a snapshot request.
    def IsSnapshotOracleRequest(self, requestHeadersDict:Dict[str, str]) -> bool:
        return WebcamHelper.c_OracleSnapshotHeaderKey in requestHeadersDict


    # Check if the special header is set, indicating this is a webcam stream request.
    def IsWebcamStreamOracleRequest(self, requestHeadersDict:Dict[str, str]) -> bool:
        return WebcamHelper.c_OracleStreamHeaderKey in requestHeadersDict


    # If the header is set to specify a camera name, this returns it. Otherwise None
    def GetOracleRequestCameraIndex(self, requestHeadersDict:Dict[str, str]) -> Optional[int]:
        value = requestHeadersDict.get(WebcamHelper.c_OracleWebcamIndexHeaderKey, None)
        if value is None:
            return None
        try:
            return int(value)
        except Exception as e:
            Sentry.OnException("WebcamHelper GetOracleRequestCameraIndex failed to convert the camera index to an int.", e)
        return None


    # Called by the OctoWebStreamHelper when a Oracle snapshot or webcam stream request is detected.
    # It's important that this function returns a OctoHttpRequest that's very similar to what the default MakeHttpCall function
    # returns, to ensure the rest of the octostream http logic can handle the response.
    def MakeSnapshotOrWebcamStreamRequest(self, httpInitialContext:HttpInitialContext, method:str, sendHeaders:Dict[str, str], uploadBuffer:UploadBody) -> HttpResultOrNone:
        cameraIndexOpt = self.GetOracleRequestCameraIndex(sendHeaders)
        if self.IsSnapshotOracleRequest(sendHeaders):
            return self.GetSnapshot(cameraIndexOpt)
        elif self.IsWebcamStreamOracleRequest(sendHeaders):
            return self.GetWebcamStream(cameraIndexOpt)
        else:
            raise Exception("Webcam helper MakeSnapshotOrWebcamStreamRequest was called but the request didn't have the oracle headers?")


    # Tries to get a webcam stream from the system using the webcam stream URL or falling back to the passed path.
    # Returns a OctoHttpResult on success and None on failure.
    #
    # On failure, this returns None. Returning None will fail out the request.
    # On success, this will return a valid OctoHttpRequest.
    def GetWebcamStream(self, cameraIndex:Optional[int]=None) -> HttpResultOrNone:
        webcamSettingsObj = self._GetWebcamSettingObj(cameraIndex)
        if webcamSettingsObj is None:
            return None
        # Wrap the entire result in the add transform function, so on success the header gets added.
        return self._AddOeWebcamTransformHeader(self._GetWebcamStreamInternal(webcamSettingsObj), webcamSettingsObj)


    def _GetWebcamStreamInternal(self, webcamSettingsObj:WebcamSettingItem) -> HttpResultOrNone:
        url = webcamSettingsObj.StreamUrl
        if not url:
            return HttpResult.Error(404, "")
        go2rtc = Go2Rtc.TryParse(url, webcamSettingsObj.Service)
        if go2rtc is not None:
            # Never return the HTML player or feed a signaling socket to a camera protocol.
            # A clean stream failure lets Quick View and Live Links continue with stills.
            return QuickCamManager.Get().GetMjpegCandidateStream(webcamSettingsObj, go2rtc.StreamUrl)
        if Go2Rtc.IsService(webcamSettingsObj.Service):
            # A player with a missing or ambiguous source can still have a valid snapshot.
            if url.lower().startswith(("ws://", "wss://")) or url.partition("?")[0].endswith(Go2Rtc.c_PlayerPaths):
                return HttpResult.Error(404, "")

        # First, check if this webcam URL needs to be handled by the QuickCam system.
        result = QuickCamManager.Get().TryGetStream(webcamSettingsObj)
        if result is not None:
            return result

        # Keep the existing relay routing and redirects for explicitly configured streams.
        return OctoHttpRequest.MakeHttpCall(self.Logger, url, OctoHttpRequest.GetPathType(url), "GET", {}, allowRedirects=True)


    # Tries to get a snapshot from the system using the snapshot URL or falling back to the mjpeg stream.
    # Returns a OctoHttpResult on success and None on failure.
    #
    # On failure, this returns None. Returning None will fail out the request.
    # On success, this will return a valid OctoHttpRequest that's fully filled out. The stream will always already be fully read, and will be FullBodyBuffer var.
    def GetSnapshot(self, cameraIndex:Optional[int]=None) -> HttpResultOrNone:
        webcamSettingsObj = self._GetWebcamSettingObj(cameraIndex)
        if webcamSettingsObj is None:
            return None
        # Wrap the entire result in the _EnsureJpegHeaderInfo function, so ensure the returned snapshot can be used by all image processing libs.
        # Wrap the entire result in the add transform function, so on success the header gets added.
        return self._AddOeWebcamTransformHeader(self._EnsureJpegHeaderInfo(self._GetSnapshotInternal(webcamSettingsObj)), webcamSettingsObj)


    def _GetSnapshotInternal(self, webcamSettingsObj:WebcamSettingItem) -> HttpResultOrNone:
        go2rtc = Go2Rtc.TryParse(webcamSettingsObj.StreamUrl, webcamSettingsObj.Service)
        if go2rtc is not None and (not webcamSettingsObj.SnapshotUrl or webcamSettingsObj.SnapshotUrl == go2rtc.SnapshotUrl):
            # The JPEG endpoint works independently of MJPEG. Don't open a stream for a snapshot.
            try:
                with WebcamUtil.OpenCameraEndpoint(go2rtc.SnapshotUrl, timeoutSec=5.0) as snapshot:
                    if snapshot.StatusCode == 200 and snapshot.Headers.get("Content-Type", "").lower().partition(";")[0].strip() == "image/jpeg":
                        snapshot.ReadAllContentFromStreamResponse(self.Logger, maxBodySizeBytes=WebcamUtil.c_MaxSnapshotFrameSizeBytes)
                        if snapshot.FullBodyBuffer is not None and WebcamUtil.HasJpegMarkers(snapshot.FullBodyBuffer):
                            return snapshot.CreateReplayCopy()
            except Exception as e:
                self.Logger.debug("Failed to fetch go2rtc snapshot (%s).", type(e).__name__)
            return None

        # First, check if this webcam URL needs to be handled by the QuickCam system.
        allowStreamFallback = go2rtc is None and not Go2Rtc.IsService(webcamSettingsObj.Service)
        result = QuickCamManager.Get().TryToGetSnapshot(webcamSettingsObj, allowStreamFallback=allowStreamFallback)
        if result is not None:
            return result

        # Next, try to get the snapshot using the string defined in settings.
        snapshotUrl = webcamSettingsObj.SnapshotUrl
        if snapshotUrl:
            # Try to make a standard http call with this snapshot url
            # Use use this HTTP call helper system because it might be somewhat tricky to know
            # Where to actually make the webcam request in terms of IP and port.
            # We use the allow redirects flag to make the API more robust, since some webcam images might need that.
            self.Logger.debug("Trying to get a snapshot using url: %s", snapshotUrl)
            octoHttpResult = OctoHttpRequest.MakeHttpCall(self.Logger, snapshotUrl, OctoHttpRequest.GetPathType(snapshotUrl), "GET", {}, allowRedirects=True)
            # If the result was successful, we are done.

            if octoHttpResult is not None and octoHttpResult.StatusCode == 200:
                return octoHttpResult
            if octoHttpResult is not None:
                octoHttpResult.Free()

        # If getting the snapshot from the snapshot URL fails, try getting a single frame from the mjpeg stream
        streamUrl = webcamSettingsObj.StreamUrl
        if not streamUrl or not allowStreamFallback:
            self.Logger.debug("Snapshot helper failed to get a snapshot from the snapshot URL, but we also don't have a stream URL.")
            return None
        return self._GetSnapshotFromStream(streamUrl)


    def _GetSnapshotFromStream(self, url:str) -> HttpResultOrNone:
        try:
            # Try to connect the the mjpeg stream using the http helper class.
            # This is required because knowing the port to connect to might be tricky.
            # We use the allow redirects flag to make the API more robust, since some webcam images might need that.
            self.Logger.debug("_GetSnapshotFromStream - Trying to get a snapshot using THE STREAM URL: %s", url)
            octoHttpResult = OctoHttpRequest.MakeHttpCall(self.Logger, url, OctoHttpRequest.GetPathType(url), "GET", {}, allowRedirects=True)
            if octoHttpResult is None:
                self.Logger.debug("_GetSnapshotFromStream - Failed to make web request.")
                return None

            # Check for success.
            if octoHttpResult.StatusCode != 200:
                self.Logger.info("Snapshot fallback failed due to the http call having a bad status: "+str(octoHttpResult.StatusCode))
                return None

            # Hold the entire response in a with block, so that we we leave it will be cleaned up, since it's most likely a streaming stream.
            with octoHttpResult:
                # Use the common logic to get the snapshot from the stream.
                result = WebcamUtil.GetSnapshotFromStream(self.Logger, octoHttpResult)
                if result is None:
                    return None

                # If successful, set values to match the fixed size body and content type.
                headers = {
                    # Set the content type to the header we got from the stream chunk.
                    "content-type": result.ContentType,
                    # It's very important this size matches the body buffer we give OctoHttpRequest, or the logic in the http loop will fail because it will keep trying to read more.
                    "content-length": str(len(result.ImageBuffer))
                }
                # Return a result. Return the full image buffer which will be used as the response body.
                return HttpResult(200, headers, url, True, fullBodyBuffer=result.ImageBuffer)
        except Exception as e:
            Sentry.OnException("Failed to get fallback snapshot.", e)
        return None


    # Returns the default webcam setting object or None if there isn't one.
    # If there isn't a default webcam name, it's assumed to be the first webcam returned in the list command.
    # If there are no webcams, this will return None
    def _GetWebcamSettingObj(self, cameraIndex:Optional[int]=None) -> Optional[WebcamSettingItem]:
        try:
            # Get the current list of webcam settings.
            webcamItems = self.ListWebcams()
            if webcamItems is None or len(webcamItems) == 0:
                return None

            # If a camera index wasn't passed, get the default index.
            if cameraIndex is None:
                cameraIndex = self.GetDefaultCameraIndex(webcamItems)

            # We will always get a default index back from the above function.
            if cameraIndex is not None and cameraIndex >= 0 and cameraIndex < len(webcamItems):
                return webcamItems[cameraIndex]

            self.Logger.warning(f"_GetWebcamSettingObj asked for {cameraIndex} but it was out of bounds. Max: {len(webcamItems)}")
            return webcamItems[WebcamHelper.c_DefaultWebcamIndex]
        except Exception as e:
            Sentry.OnException("WebcamHelper _GetWebcamSettingObj exception.", e)
        return None


    # Returns the currently known list of webcams.
    # The order they are returned is the order the use sees them.
    # The default is usually the index 0.
    def ListWebcams(self) -> Optional[List[WebcamSettingItem]]:
        try:
            # Get the webcams from the platform.
            platformWebcamItems = self.WebcamPlatformHelperInterface.GetWebcamConfig()
            ret = None if platformWebcamItems is None else list(platformWebcamItems)

            # Check if there are any plugin local items to return.
            # Note the cameras returned from ListWebcams() must always be first - the bambu logic depends on this! (see GetSnapshot_Override)
            pluginLocalWebcamItems = self.GetPluginLocalWebcamList()
            if pluginLocalWebcamItems is not None and len(pluginLocalWebcamItems) > 0:
                if ret is None:
                    ret = list(pluginLocalWebcamItems)
                else:
                    ret.extend(pluginLocalWebcamItems)

            # Ensure we got something
            if ret is None or len(ret) == 0:
                return None
            return ret
        except Exception as e:
            Sentry.OnException("WebcamHelper ListWebcams exception.", e)
        return None


    # Checks if the result was success and if so adds the common header.
    # Returns the octoHttpResult, so the function is chainable
    def _AddOeWebcamTransformHeader(self, octoHttpResult:HttpResultOrNone, settings:Optional[WebcamSettingItem]) -> HttpResultOrNone:
        if octoHttpResult is None or octoHttpResult.StatusCode > 300:
            return octoHttpResult

        # Default to none
        transformStr = "none"

        # If there are any settings build a string with them all concatenated.
        if settings is not None and (settings.FlipH or settings.FlipV or settings.Rotation != 0):
            transformStr = ""
            if settings.FlipH:
                transformStr += "fliph "
            if settings.FlipV:
                transformStr += "flipv "
            if settings.Rotation != 0:
                transformStr += "rotate="+str(settings.Rotation)+" "

        # Set the header
        octoHttpResult.Headers[WebcamHelper.c_OeWebcamTransformHeaderKey] = transformStr
        return octoHttpResult


    # Checks if the result was success and if so checks if the image is a jpeg and if the header info is set correctly.
    # For some webcam servers, we have seen them return jpegs that have incomplete jpeg binary header data, which breaks some image processing libs.
    # This seems to break ImageSharp and it also breaks whatever Telegram uses on it's server side for processing.
    # To combat this, we will check if the image is a jpeg, and if so, ensure the header is set correctly.
    #
    # Returns the octoHttpResult, so the function is chainable
    def _EnsureJpegHeaderInfo(self, octoHttpResult:HttpResultOrNone) -> HttpResultOrNone:
        # Ensure we got a result.
        if octoHttpResult is None or octoHttpResult.StatusCode != 200:
            return octoHttpResult
        # The GetSnapshot API will always return the fully buffered snapshot.
        # If there already isn't a full buffered body, make one now.
        buf = octoHttpResult.FullBodyBuffer
        if buf is None:
            # This will read the entire stream and store it into the FullBodyBuffer
            octoHttpResult.ReadAllContentFromStreamResponse(self.Logger)
            buf = octoHttpResult.FullBodyBuffer
            if buf is None:
                self.Logger.error("_EnsureJpegHeaderInfo got a null body read from ReadAllContentFromStreamResponse")
                return None

        # HTTP encoding is independent of the tunnel. A compressed or partial snapshot must not
        # be inspected as JPEG bytes, and an origin's no-transform/signature prevents byte repair.
        # Still buffer these responses above to preserve GetSnapshot's contract for notifications.
        contentEncoding = octoHttpResult.Headers.get("Content-Encoding", "").strip().lower()
        if (contentEncoding not in ("", "identity") or "Content-Range" in octoHttpResult.Headers
                or HttpHeaderPolicy.HasNoTransform(octoHttpResult.Headers.items())
                or "Signature" in octoHttpResult.Headers or "Signature-Input" in octoHttpResult.Headers):
            return octoHttpResult

        repair = WebcamUtil.EnsureJpegHeaderInfoWithDetails(self.Logger, buf)
        imgBuffer = repair.ImageBuffer
        # APP0 identifier repair edits the input buffer in place, so comparing the two buffers
        # afterward would miss it. The repair result tells us whether the JPEG bytes changed.
        if repair.FixMode in (WebcamUtil.c_JpegHeaderFixModeSetApp0Identifier, WebcamUtil.c_JpegHeaderFixModeInsertApp0):
            # Repaired JPEG bytes no longer match the origin's validators or digests.
            for name in ("ETag", "Last-Modified", "Content-MD5", "Digest", "Content-Digest", "Repr-Digest", "Accept-Ranges"):
                octoHttpResult.Headers.pop(name, None)
            octoHttpResult.Headers["Content-Length"] = str(len(imgBuffer))
        octoHttpResult.SetFullBodyBuffer(imgBuffer)
        return octoHttpResult


    def GetDevAddress(self) -> str:
        return OctoHttpRequest.GetLocalhostAddress()+":"+str(OctoHttpRequest.GetLocalOctoPrintPort())


    # A static helper that provides common logic to detect urls for camera-streamer.
    #
    # Both OctoPrint and Klipper are using camera-streamer for WebRTC webcam streaming. If the system is going to be WebRTC based,
    # it's going to be camera-streamer. There are a ton of other streaming types use commonly, the most common being jmpeg from server sources, as well as HLS, and more.
    #
    # This function is designed to detect the camera-streamer URLs and fix them up for our internal use. We support WebRTC via the Klipper or OctoPrint portals,
    # but for all of our service related streaming we can't support WebRTC. For things like Live Links, WebRTC would expose the WAN IP of the user's device.
    # Thus, for anything internally to OctoEverywhere, we convert camera-streamer's webrtc stream URL to jmpeg.
    #
    # If the camera-streamer webrtc stream URL is found, the correct camera-streamer jmpeg stream is returned.
    # Otherwise None is returned.
    @staticmethod
    def DetectWebRTCStreamUrlAndTranslate(logger:logging.Logger, streamUrl:Optional[str]) -> Optional[str]:
        # Ensure there's something to work with
        if streamUrl is None:
            return None

        # Match the camera-streamer endpoint only. A player, signaling API or query
        # parameter containing "/webrtc" has different semantics.
        parts = urlsplit(streamUrl)
        path = parts.path.lower()
        if not path.endswith("/webrtc") or path.endswith("/api/webrtc"):
            return None

        # This is camera-streamer.
        # We want to preserver the URL before the /webrtc, and only replace the /webrtc.
        # This should be something like /webcam/webrtc or /camera/webrtc, but it might also be /webcam2/webrtc or something else.
        possibleStreamUrl = parts._replace(path=parts.path[:-len("/webrtc")] + "/stream", query="", fragment="").geturl()

        # Some versions of camera streamer use /webcam/stream, others need /webcam/stream.mjpg, like on the Snapmaker U1 custom firmware.
        # So we need to first try /stream and see if it's a valid jmpeg stream, and if not try /stream.mjpg
        # If we fail, we go with /stream anyway since it's the most common.
        def testForJMPEGStream(url:str) -> bool:
            try:
                result = OctoHttpRequest.MakeHttpCall(logger, url, OctoHttpRequest.GetPathType(url), "GET", timeoutSec=1.0)
                if result is None:
                    raise Exception("MakeHttpCall returned None")
                # Ensure we use a with clause so the stream body is closed after we are done.
                with result:
                    if result.StatusCode != 200:
                        raise Exception(f"MakeHttpCall returned a non-200 error code. {result.StatusCode}")
                    # Check the content type to see if it's mjpeg
                    contentType = result.Headers.get("content-type", "").lower()
                    if "multipart/x-mixed-replace" in contentType:
                        # This is good, return this URL.
                        return True
            except Exception as e:
                logger.debug("DetectWebRTCStreamUrlAndTranslate test URL [%s] failed to validate as mjpeg stream. %s", url, e)
            return False

        # Try the most common .../stream first
        if testForJMPEGStream(possibleStreamUrl):
            logger.debug("DetectWebRTCStreamUrlAndTranslate translated WebRTC URL [%s] to mjpeg stream URL [%s]", streamUrl, possibleStreamUrl)
            return possibleStreamUrl

        # Try adding the less common .mjpg suffix
        # Note, the snapmaker seems to be the only printer that uses this .mjpg for now, which is good, because we need to force 10fps on it.
        # The problem is it tries to stream 1080p at 30FPS, which the wifi struggles handling. 10fps is totally fine, so we use it.
        # IMPORTANT! If we change this fps arg (which would also break the server) we must update the QuickCamManager._NormalizeQuickCamUrl fps value.
        possibleStreamUrlMjpg = possibleStreamUrl + f"{QuickCamManager.c_JMpegExtension}?{QuickCamManager.c_FpsGetParam}=10"
        if testForJMPEGStream(possibleStreamUrlMjpg):
            logger.debug("DetectWebRTCStreamUrlAndTranslate translated WebRTC URL [%s] to mjpeg stream URL [%s]", streamUrl, possibleStreamUrlMjpg)
            return possibleStreamUrlMjpg

        # If we fail, default to the most common /stream url.
        logger.debug("DetectWebRTCStreamUrlAndTranslate translated WebRTC URL [%s] to mjpeg stream URL [%s] (defaulted)", streamUrl, possibleStreamUrl)
        return possibleStreamUrl


    # A static helper that provides common logic to detect webcam urls missing a directory slash.
    # This works for any url that has the following format: '*webcam*?action=*'
    #
    # This is mostly a problem in Klipper, but if the webcam/?action=stream URL is formatted as 'webcam?action=stream' and the proxy was nginx, it will cause a redirect to 'webcam/?action=stream'.
    # This is ok, but it causes an extra hop before the webcam can show. Also internally this used to break the Snapshot logic, as we didn't follow redirects, so getting
    # a snapshot locally would break. We added the ability for non-proxy http calls to follow redirects, so this is no longer a problem.
    #
    # If the slash is detected to be missing, this function will return the URL with the slash added correctly.
    # Otherwise, it returns None.
    @staticmethod
    def FixMissingSlashInWebcamUrlIfNeeded(logger:logging.Logger, webcamUrl:str) -> Optional[str]:
        # First, the stream must have webcam* and ?action= in it, otherwise, we don't care.
        streamUrlLower = webcamUrl.lower()
        webcamLocation = streamUrlLower.find("webcam")
        actionLocation = streamUrlLower.find("?action=")
        if webcamLocation == -1 or actionLocation == -1:
            return None

        # Next, we must we need to remember that some urls might be like 'webcam86?action=*', so we have to exclude the number.
        # We know that if we found ?action= there must be a / before the ?
        if actionLocation == 0:
            # This shouldn't happen, but we should check.
            return None
        if streamUrlLower[actionLocation-1] == '/':
            # The URL is good we know that just before ?action= there is a /
            return None

        # We know there is no slash before action, add it.
        newWebcamUrl = webcamUrl[:actionLocation] + "/" + webcamUrl[actionLocation:]
        logger.info(f"Found incorrect webcam url, updating. [{webcamUrl}] -> [{newWebcamUrl}]")
        return newWebcamUrl


    #
    # Plugin Webcam Logic.
    # The default camera is always set and stored as the name, since the camera index can change over time.
    # But it's always gotten as the index of the current list of cameras.
    #
    # The plugin can also have a local list of cameras it will add to the main get cameras result, so that users can
    # setup their own cameras in the plugin settings on the website. This is used for systems like the Bambu, where there's no other UI for settings.
    #

    # Sets the default camera name and writes it to the settings file.
    def SetDefaultCameraName(self, name:str) -> None:
        name = name.lower()
        self.DefaultCameraName = name
        self._SavePluginWebcamSettings()


    # Returns the default camera index. This will always return an int.
    # If there is not a default currently set, this returns the WebcamHelper.c_DefaultWebcamIndex, which is index 0.
    def GetDefaultCameraIndex(self, webcamItemList:List[WebcamSettingItem]) -> int:
        # If there is no name currently, the default is 0.
        if self.DefaultCameraName is None:
            return WebcamHelper.c_DefaultWebcamIndex

        # Try to find the name that was last set.
        count = 0
        for i in webcamItemList:
            if i.Name.lower() == self.DefaultCameraName:
                return count
            count += 1

        # We didn't find it, return the default.
        return WebcamHelper.c_DefaultWebcamIndex


    # Returns a list of any plugin local webcam settings objects.
    # These objects will be merged into the main list of webcams settings objects
    def GetPluginLocalWebcamList(self, returnDisabledItems:bool = False) -> List[WebcamSettingItem]:
        # If there's nothing return or we are returning everything, return the list.
        if len(self.LocalPluginWebcamSettingsObjects) == 0 or returnDisabledItems:
            return self.LocalPluginWebcamSettingsObjects
        # Otherwise return the list of enabled objects.
        ret:List[WebcamSettingItem] = []
        for i in self.LocalPluginWebcamSettingsObjects:
            if i.Enabled:
                ret.append(i)
        return ret


    # Sets the local plugin webcam settings objects.
    def SetPluginLocalWebcamList(self, newList:List[WebcamSettingItem]) -> bool:
        # Validate the new list of webcam items.
        for i in newList:
            if i.Validate(self.Logger) is False:
                self.Logger.warning(f"SetPluginLocalWebcamList failed to validate the webcam settings object. {i.Name}")
                return False

        # Set the new list.
        self.LocalPluginWebcamSettingsObjects = newList

        # Save the settings
        return self._SavePluginWebcamSettings()


    # Saves the currently set plugin webcam settings to the settings file.
    def _SavePluginWebcamSettings(self) -> bool:
        try:
            # Convert the local webcam settings objects to dicts
            localWebcamSettingsDict:List[Dict[str, Any]] = []
            for i in self.LocalPluginWebcamSettingsObjects:
                localWebcamSettingsDict.append(i.Serialize())

            # Create the settings object
            settings = {
                "DefaultWebcamName" : self.DefaultCameraName,
                "LocalPluginWebcamSettings": localWebcamSettingsDict
            }

            # Save
            with open(self.SettingsFilePath, encoding="utf-8", mode="w") as f:
                f.write(json.dumps(settings))
            return True
        except Exception as e:
            self.Logger.error("SetDefaultCameraName failed "+str(e))
        return False


    # Loads the current name from our settings file.
    def _LoadPluginWebcamSettings(self) -> None:
        try:
            # Default the settings.
            self.DefaultCameraName = None
            self.LocalPluginWebcamSettingsObjects = []

            # First check if there's a file.
            if os.path.exists(self.SettingsFilePath) is False:
                return

            # Try to open it and get the key. Any failure will null out the key.
            with open(self.SettingsFilePath, encoding="utf-8") as f:
                data = json.load(f)

            # Get the default webcam name.
            name:str = data.get("DefaultWebcamName", None)
            if name is not None and len(name) > 0:
                self.DefaultCameraName = name.lower()

            # Set the local plugin webcam setting items.
            items:dict = data.get("LocalPluginWebcamSettings", None)
            if items is not None and len(items) > 0:
                for i in items:
                    wsi = WebcamSettingItem.Deserialize(i, self.Logger)
                    if wsi is not None:
                        self.LocalPluginWebcamSettingsObjects.append(wsi)

            self.Logger.info(f"Webcam settings loaded. Default camera name: {self.DefaultCameraName}, Local Webcam Settings Items: {len(self.LocalPluginWebcamSettingsObjects)}")
        except Exception as e:
            self.Logger.error("_LoadDefaultCameraName failed "+str(e))
