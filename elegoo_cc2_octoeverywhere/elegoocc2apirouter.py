from typing import Optional
from urllib.parse import parse_qsl

from octoeverywhere.compat import Compat
from octoeverywhere.interfaces import IApiRouteHandler
from octoeverywhere.octohttprequest import OctoHttpRequest
from octoeverywhere.octostreammsgbuilder import OctoStreamMsgBuilder
from octoeverywhere.Proto.HttpInitialContext import HttpInitialContext
from octoeverywhere.Proto.PathTypes import PathTypes


class ElegooCc2ApiRouter(IApiRouteHandler):

    # Each listener has a fixed purpose. Retrying a failed PUT would replay the same chunk.
    AllowHttpFallback = False

    # These are the file URLs used by the Elegoo slicer for internal storage, USB and the SD card.
    # They are always on port 80, even if the printer is running a different web frontend.
    c_FileApiPaths = ("/upload", "/upload/udisk", "/upload/sdcard", "/download", "/download/udisk", "/download/sdcard")

    @staticmethod
    def Init(frontendPort:int=80) -> None:
        # The file API is on port 80. A fallback to the camera would return HTTP 200 and JPEG frames for a failed upload.
        OctoHttpRequest.SetLocalOctoPrintPort(80)
        OctoHttpRequest.SetLocalHttpProxyPort(80)
        OctoHttpRequest.SetLocalHttpProxyIsHttps(False)
        Compat.SetApiRouterHandler(ElegooCc2ApiRouter(frontendPort))


    def __init__(self, frontendPort:int=80) -> None:
        self.FrontendPort = frontendPort


    # !! Interface Function !!
    def GetHttpHostHeader(self, httpInitialContext:HttpInitialContext) -> Optional[str]:
        if self.FrontendPort == 80 or httpInitialContext.PathType() != PathTypes.Relative:
            return None
        path = OctoStreamMsgBuilder.BytesToString(httpInitialContext.Path())
        if path is None or self._IsCameraStream(path):
            return None
        return self._GetFrontendHost(path)


    # !! Interface Function !!
    def MapRelativePathToAbsolutePathIfNeeded(self, relativeUrl:str, protocol:str) -> Optional[str]:
        if protocol == "ws://":
            # The dashboard uses MQTT over WebSocket on its own listener.
            return f"ws://{OctoHttpRequest.GetLocalhostAddress()}:9001{relativeUrl}"
        if protocol == "http://":
            if self._IsCameraStream(relativeUrl):
                return f"http://{OctoHttpRequest.GetLocalhostAddress()}:8080{relativeUrl}"
            host = self._GetFrontendHost(relativeUrl)
            if host is not None:
                return f"http://{host}{relativeUrl}"
        return None


    def _GetFrontendHost(self, relativeUrl:str) -> Optional[str]:
        if self.FrontendPort == 80 or relativeUrl.partition("?")[0] in ElegooCc2ApiRouter.c_FileApiPaths:
            return None
        # Discovery can update the printer's IP after startup.
        return f"{OctoHttpRequest.GetLocalhostAddress()}:{self.FrontendPort}"


    # Older dashboards requested the camera directly at /?action=stream&_t=...
    @staticmethod
    def _IsCameraStream(relativeUrl:str) -> bool:
        return relativeUrl.startswith("/?") and ("action", "stream") in parse_qsl(relativeUrl[2:])
