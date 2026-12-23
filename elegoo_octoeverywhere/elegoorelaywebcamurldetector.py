import logging
from typing import Dict
from urllib.parse import parse_qsl

from octoeverywhere.Webcam.webcamhelper import WebcamHelper
from octoeverywhere.interfaces import IRelayWebcamStreamDetector

# Detects if an incoming relay request is a webcam stream request and modifies the request if needed.
class ElegooRelayWebcamUrlDetector(IRelayWebcamStreamDetector):


    def __init__(self, logger:logging.Logger, useCustomFrontend:bool=False):
        self.Logger = logger
        self.UseCustomFrontend = useCustomFrontend


    # !! Interface Function !!
    # This function takes in the incoming relay http request and rewrites the URL or adds to the request if needed.
    def OnIncomingRelayRequest(self, relativeOrAbsolutePath:str, headers:Dict[str, str]) -> None:
        if self.UseCustomFrontend:
            # CC2 Control uses /camera/ when loaded over https. We need to use our normal webcam
            # logic so the plugin turns the camera on. Only match the exact paths here, since
            # /api/snapshot for example is the printer state, not a webcam snapshot.
            path, _, query = relativeOrAbsolutePath.partition("?")
            if path == "/camera/":
                if any(key == "snapshot" for key, _ in parse_qsl(query, keep_blank_values=True)):
                    headers[WebcamHelper.c_OracleSnapshotHeaderKey] = "true"
                else:
                    headers[WebcamHelper.c_OracleStreamHeaderKey] = "true"
            elif path == "/video":
                headers[WebcamHelper.c_OracleStreamHeaderKey] = "true"
            elif path == "/snapshot":
                headers[WebcamHelper.c_OracleSnapshotHeaderKey] = "true"
            return

        # Since the Elegoo web frontend is always the same, we don't need to do anything too fancy.
        # <ip>:3031/video is the path the frontend uses, but the server must re-write it anyways to correct the port.
        urlLower = relativeOrAbsolutePath.lower()
        if urlLower.find("/video") != -1:
            self.Logger.debug("ElegooRelayWebcamStreamDetector: Detected webcam stream request, adding oracle headers. Url: %s", relativeOrAbsolutePath)
            headers[WebcamHelper.c_OracleStreamHeaderKey] = "true"
        # Snapshots don't exist yet, but if so, we will be ready.
        if urlLower.find("/snapshot") != -1:
            self.Logger.debug("ElegooRelayWebcamStreamDetector: Detected webcam snapshot request, adding oracle headers. Url: %s", relativeOrAbsolutePath)
            headers[WebcamHelper.c_OracleSnapshotHeaderKey] = "true"
