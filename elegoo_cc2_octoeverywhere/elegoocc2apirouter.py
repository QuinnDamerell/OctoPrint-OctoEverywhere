from typing import Optional
from urllib.parse import parse_qsl, urlsplit

from octoeverywhere.compat import Compat
from octoeverywhere.interfaces import IApiRouteHandler
from octoeverywhere.octohttprequest import OctoHttpRequest


class ElegooCc2ApiRouter(IApiRouteHandler):

    # Each listener has a fixed purpose. Retrying a failed PUT would replay the same chunk.
    AllowHttpFallback = False

    # The printer's own web server, which also serves the file API.
    StockWebPort = 80

    # Paths that always go to the printer's file API on port 80, whatever the frontend port is.
    FileApiPaths = ("/upload",)

    @staticmethod
    def Init(frontendPort:Optional[int]=None) -> None:
        # The file API is on port 80. A fallback to the camera would return HTTP 200 and JPEG frames for a failed upload.
        OctoHttpRequest.SetLocalOctoPrintPort(ElegooCc2ApiRouter.StockWebPort)
        OctoHttpRequest.SetLocalHttpProxyPort(ElegooCc2ApiRouter.StockWebPort)
        OctoHttpRequest.SetLocalHttpProxyIsHttps(False)
        Compat.SetApiRouterHandler(ElegooCc2ApiRouter(frontendPort))


    def __init__(self, frontendPort:Optional[int]=None) -> None:
        # Community firmware can serve its own web interface on another port of the printer. When the relay
        # frontend port is set to it, the web interface is relayed from there, while the file API, the camera
        # and the MQTT WebSocket keep their own listeners. Unset or 80 keeps the stock behavior.
        self.FrontendPort:Optional[int] = None
        if frontendPort is not None and frontendPort != ElegooCc2ApiRouter.StockWebPort and 0 < frontendPort < 65536:
            self.FrontendPort = frontendPort


    def MapRelativePathToAbsolutePathIfNeeded(self, relativeUrl:str, protocol:str) -> Optional[str]:
        if protocol == "ws://":
            # The dashboard uses MQTT over WebSocket on its own listener.
            port = 9001
        elif protocol == "http://" and relativeUrl.startswith("/?") and ("action", "stream") in parse_qsl(relativeUrl[2:]):
            # Older dashboards requested the camera directly at /?action=stream&_t=...
            port = 8080
        elif protocol == "http://" and self.FrontendPort is not None and urlsplit(relativeUrl).path not in ElegooCc2ApiRouter.FileApiPaths:
            # A web interface configured on another port.
            port = self.FrontendPort
        else:
            return None

        # Discovery can update the printer's address after startup.
        return f"{protocol}{OctoHttpRequest.GetLocalhostAddress()}:{port}{relativeUrl}"
