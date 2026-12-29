from typing import Optional
from urllib.parse import parse_qs, urlsplit


class Go2Rtc:
    c_PlayerPaths = ("/stream.html", "/webrtc.html", "/api/webrtc", "/api/ws")

    # A player URL describes a source, not which codecs it can supply. These HTTP endpoints
    # are candidates only. Keep the configured URLs intact for the UI and for future discovery.
    def __init__(self, streamUrl:str, snapshotUrl:str):
        self.StreamUrl = streamUrl
        self.SnapshotUrl = snapshotUrl


    @staticmethod
    def IsService(service:Optional[str]) -> bool:
        return service is not None and service.strip().lower() in ("webrtc-go2rtc", "go2rtc")


    @staticmethod
    def TryParse(streamUrl:Optional[str], service:Optional[str]) -> Optional["Go2Rtc"]:
        if not streamUrl or (service and not Go2Rtc.IsService(service)):
            return None
        # Older Moonraker databases can omit the service. Require both the endpoint and
        # an unambiguous source, even when the camera advertises go2rtc.
        if "src=" not in streamUrl or streamUrl.startswith("//"):
            return None
        try:
            parts = urlsplit(streamUrl)
            if parts.scheme not in ("", "http", "https", "ws", "wss") or bool(parts.scheme) != bool(parts.hostname):
                return None
            sources = parse_qs(parts.query, keep_blank_values=True).get("src", [])
            if len(sources) != 1 or not sources[0].strip():
                return None
        except ValueError:
            return None

        path = parts.path if parts.path.startswith("/") else "/" + parts.path
        for suffix in Go2Rtc.c_PlayerPaths + ("/api/stream.mjpeg",):
            if path.endswith(suffix):
                # Only change the path. In particular, don't re-encode signed parameters,
                # lowercase source names, or lose a reverse proxy's path prefix.
                prefix = path[:-len(suffix)]
                scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, parts.scheme)
                base = parts._replace(scheme=scheme, fragment="")
                return Go2Rtc(base._replace(path=prefix + "/api/stream.mjpeg").geturl(),
                              base._replace(path=prefix + "/api/frame.jpeg").geturl())
        return None
