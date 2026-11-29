from typing import Optional
from urllib.parse import parse_qsl

from octoeverywhere.compat import Compat
from octoeverywhere.interfaces import IApiRouteHandler
from octoeverywhere.octohttprequest import OctoHttpRequest


class ElegooCc2ApiRouter(IApiRouteHandler):

    # Each listener has a fixed purpose. Retrying a failed PUT would replay the same chunk.
    AllowHttpFallback = False

    @staticmethod
    def Init() -> None:
        # The file API is on port 80. A fallback to the camera would return HTTP 200 and JPEG frames for a failed upload.
        OctoHttpRequest.SetLocalOctoPrintPort(80)
        OctoHttpRequest.SetLocalHttpProxyPort(80)
        OctoHttpRequest.SetLocalHttpProxyIsHttps(False)
        Compat.SetApiRouterHandler(ElegooCc2ApiRouter())


    def MapRelativePathToAbsolutePathIfNeeded(self, relativeUrl:str, protocol:str) -> Optional[str]:
        if protocol == "ws://":
            # The dashboard uses MQTT over WebSocket on its own listener.
            port = 9001
        elif protocol == "http://" and relativeUrl.startswith("/?") and ("action", "stream") in parse_qsl(relativeUrl[2:]):
            # Older dashboards requested the camera directly at /?action=stream&_t=...
            port = 8080
        else:
            return None

        # Discovery can update the printer's address after startup.
        return f"{protocol}{OctoHttpRequest.GetLocalhostAddress()}:{port}{relativeUrl}"
