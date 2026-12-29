import io
import logging
import threading
import time
import unittest
from unittest.mock import Mock, patch

import requests
import urllib3

from tests.test_dependency_stubs import InstallTestDependencyStubs

InstallTestDependencyStubs()

# pylint: disable=wrong-import-position,protected-access
from moonraker_octoeverywhere.moonrakerwebcamhelper import MoonrakerWebcamHelper  # noqa: E402
from octoeverywhere.buffer import Buffer  # noqa: E402
from octoeverywhere.httpresult import HttpResult  # noqa: E402
from octoeverywhere.httpsessions import HttpSessions  # noqa: E402
from octoeverywhere.octohttprequest import OctoHttpRequest  # noqa: E402
from octoeverywhere.Webcam.go2rtc import Go2Rtc  # noqa: E402
from octoeverywhere.Webcam.quickcam import QuickCamManager  # noqa: E402
from octoeverywhere.Webcam.webcamhelper import WebcamHelper  # noqa: E402
from octoeverywhere.Webcam.webcamutil import WebcamUtil  # noqa: E402


JPEG = b"\xff\xd8" + WebcamUtil.c_JfifApp0Header + b"x" * 512 + b"\xff\xd9"
MULTIPART = 'multipart/x-mixed-replace; boundary="frame"'


def frame(data=JPEG):
    return b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(data) + data + b"\r\n"


def response(contentType, body=b"", status=200):
    result = requests.Response()
    result.status_code = status
    result.headers["Content-Type"] = contentType
    result.headers["Content-Length"] = str(len(body))
    result.raw = urllib3.response.HTTPResponse(body=io.BytesIO(body), headers=dict(result.headers), preload_content=False)
    return result


class TestGo2RtcWebcam(unittest.TestCase):
    def setUp(self):
        logger = logging.getLogger("TestGo2RtcWebcam")
        self.discovery = MoonrakerWebcamHelper.__new__(MoonrakerWebcamHelper)
        self.discovery.Logger = logger
        self.platform = Mock()
        self.platform.ShouldQuickCamStreamKeepRunning.return_value = False
        self.manager = QuickCamManager(logger, self.platform)
        with patch.object(WebcamHelper, "_LoadPluginWebcamSettings"):
            self.helper = WebcamHelper(logger, self.platform, "")
        self.session = Mock()
        for p in (
            patch.object(QuickCamManager, "Get", return_value=self.manager),
            patch.object(HttpSessions, "GetSession", return_value=self.session),
            patch.object(OctoHttpRequest, "LocalHostAddress", "printer.lan"),
            patch.object(OctoHttpRequest, "LocalHttpProxyPort", 4408),
            patch.object(OctoHttpRequest, "LocalHttpProxyIsHttps", False),
        ):
            p.start()
            self.addCleanup(p.stop)


    def discover(self, **overrides):
        item = {
            "name": "Chamber", "enabled": True, "service": "webrtc-go2rtc",
            "stream_url": "/webcam/stream.html?src=chamber",
            "snapshot_url": "/webcam/api/frame.jpeg?src=chamber",
        }
        item.update(overrides)
        cam = self.discovery._TryToParseWebcamApiItem(item)
        self.assertIsNotNone(cam)
        self.platform.GetWebcamConfig.return_value = [cam]
        return cam


    def test_discovery_keeps_original_settings_and_does_no_io(self):
        with patch.object(OctoHttpRequest, "MakeHttpCall") as relay, patch("requests.get") as request:
            cam = self.discover(stream_url="proxy/api/webrtc?src=Front", snapshot_url="")
            self.assertEqual(cam.StreamUrl, "/proxy/api/webrtc?src=Front")
            self.assertEqual(cam.Service, "webrtc-go2rtc")
            self.assertFalse(cam.SnapshotUrl)
            self.assertNotIn("Service", cam.Serialize())
            legacy = self.discovery._TryToParseMoonrakerWebcamDbEntry({
                "name": "Front", "urlStream": "/proxy/webrtc.html?src=Front",
            })
            self.assertEqual(legacy.StreamUrl, "/proxy/webrtc.html?src=Front")
            request.assert_not_called()
            relay.assert_not_called()
            self.session.request.assert_not_called()


    def test_endpoints_preserve_origin_path_source_and_signed_query(self):
        query = "?src=Tool%20Head%2B1&customAuth=a%2Fb%3D"
        for endpoint in ("stream.html", "webrtc.html", "api/webrtc", "api/ws"):
            for scheme, http in (("https", "https"), ("http", "http"), ("wss", "https"), ("ws", "http")):
                urls = Go2Rtc.TryParse(f"{scheme}://cam:1984/Proxy/{endpoint}{query}#discard", "webrtc-go2rtc")
                self.assertEqual(urls.StreamUrl, f"{http}://cam:1984/Proxy/api/stream.mjpeg{query}")
                self.assertEqual(urls.SnapshotUrl, f"{http}://cam:1984/Proxy/api/frame.jpeg{query}")


    def test_ambiguous_or_unrelated_urls_are_not_rewritten(self):
        for url in ("/stream.html", "/stream.html?src=", "/stream.html?src=a&src=b", "/api/ws?src=%20",
                    "/other?path=/api/webrtc&src=x", "/webrtc?src=x", "rtsp://cam/api/ws?src=x",
                    "//other/stream.html?src=x", "http://[broken/stream.html?src=x"):
            self.assertIsNone(Go2Rtc.TryParse(url, "webrtc-go2rtc"), url)
        self.assertIsNone(Go2Rtc.TryParse("/stream.html?src=x", "unrelated"))


    def test_missing_stream_is_cached_per_camera_and_does_not_block_stills(self):
        self.discover(flip_vertical=True)
        self.session.request.side_effect = [
            response("image/jpeg", JPEG), response("text/plain", status=404), response("image/jpeg", JPEG),
            response("text/plain", status=404),
        ]
        with patch.object(OctoHttpRequest, "MakeHttpCall") as relay:
            for _ in range(2):
                with self.helper.GetSnapshot() as snapshot:
                    self.assertEqual(snapshot.FullBodyBuffer.Get(), JPEG)
                    self.assertEqual(snapshot.Headers["x-oe-webcam-transform"], "flipv ")
                with self.helper.GetWebcamStream() as stream:
                    self.assertEqual(stream.StatusCode, 404)
            # Re-discovery invalidates even a cached negative result at the same URL.
            self.discover()
            self.assertEqual(self.helper.GetWebcamStream().StatusCode, 404)
            relay.assert_not_called()
        requested = [call[0][1] for call in self.session.request.call_args_list]
        prefix = "http://printer.lan:4408/webcam/api/"
        self.assertEqual(requested, [prefix + name + "?src=chamber" for name in (
            "frame.jpeg", "stream.mjpeg", "frame.jpeg", "stream.mjpeg")])


    def test_manual_config_shares_backoff_and_transient_failure_can_retry(self):
        self.discovery.Config = Mock()
        self.discovery.ResultsLock = threading.Lock()
        self.discovery.KickOffWebcamSettingsUpdate = Mock()
        self.discovery.Config.GetBoolRequired.return_value = False
        self.discovery.Config.GetStrRequired.side_effect = ["/stream.html?src=One", "/api/frame.jpeg?src=One"]
        self.discovery.Config.GetIntRequired.return_value = 0
        self.discovery._ReadManuallySetValues()
        self.platform.GetWebcamConfig.side_effect = self.discovery.GetWebcamConfig
        self.session.request.side_effect = [requests.Timeout(), response("text/plain", status=404)]
        self.assertEqual(self.helper.GetWebcamStream().StatusCode, 404)
        self.assertEqual(self.helper.GetWebcamStream().StatusCode, 404)
        self.session.request.assert_called_once()
        with patch("time.monotonic", return_value=time.monotonic() + 31):
            self.assertEqual(self.helper.GetWebcamStream().StatusCode, 404)
        self.assertEqual(self.session.request.call_count, 2)


    def test_explicit_mjpeg_discovers_stills_on_the_frontend(self):
        with patch("requests.get") as legacy, patch.object(OctoHttpRequest, "LocalHttpProxyIsHttps", True):
            cam = self.discover(stream_url="/api/stream.mjpeg?src=Left", snapshot_url=None)
            self.assertEqual(cam.StreamUrl, "/api/stream.mjpeg?src=Left")
            legacy.assert_not_called()
            self.session.request.return_value = response("image/jpeg", JPEG)
            with self.helper.GetSnapshot() as result:
                self.assertEqual(result.FullBodyBuffer.Get(), JPEG)
            self.assertEqual(self.session.request.call_args[0][1], "https://printer.lan:4408/api/frame.jpeg?src=Left")


    def test_bad_candidates_fail_cleanly_without_redirects_or_port_fallbacks(self):
        for result in (
            response("text/html", b"<html>player</html>"), response("image/jpeg", JPEG),
            response(MULTIPART), response("multipart/x-mixed-replace", frame()),
            response(MULTIPART, frame().replace(b"--frame", b"--wrong")),
            response(MULTIPART, frame(b"bad jpeg")), response(MULTIPART, frame()[:-10]),
            response("text/plain", status=302), response("text/plain", status=503), requests.Timeout(),
        ):
            self.discover(stream_url="https://camera:1984/api/webrtc?src=Right&custom=Token")
            self.session.request.reset_mock()
            self.session.request.side_effect = [result]
            self.assertEqual(self.helper.GetWebcamStream().StatusCode, 404)
            self.assertEqual(self.helper.GetWebcamStream().StatusCode, 404)
            self.session.request.assert_called_once_with(
                "GET", "https://camera:1984/api/stream.mjpeg?src=Right&custom=Token",
                headers={"Accept-Encoding": "identity"}, timeout=2.0, stream=True, allow_redirects=False, verify=False)
            if isinstance(result, requests.Response):
                self.assertTrue(result.raw.closed)


    def test_missing_snapshot_uses_frame_endpoint_without_a_stream_probe(self):
        self.discover(stream_url="wss://cam:8443/api/ws?src=Back", snapshot_url=None)
        padded = JPEG + b"\x00" * 12
        self.session.request.side_effect = [response("image/jpeg", padded), response("image/jpeg", b"not jpeg")]
        with self.helper.GetSnapshot() as result:
            self.assertEqual(result.FullBodyBuffer.Get(), padded)
        self.assertIsNone(self.helper.GetSnapshot())
        self.assertEqual([c[0][1] for c in self.session.request.call_args_list], ["https://cam:8443/api/frame.jpeg?src=Back"] * 2)


    def test_explicit_snapshot_wins_even_with_a_signaling_socket(self):
        for url in ("ws://cam/api/ws?src=Main", "ws://cam/api/ws", "/stream.html?src=a&src=b"):
            self.discover(stream_url=url, snapshot_url="other/still.jpg")
            result = HttpResult(200, {"Content-Type": "image/jpeg"}, "/other/still.jpg", False, fullBodyBuffer=Buffer(JPEG))
            with patch.object(OctoHttpRequest, "MakeHttpCall", return_value=result) as relay:
                with self.helper.GetSnapshot() as snapshot:
                    self.assertEqual(snapshot.FullBodyBuffer.Get(), JPEG)
                self.assertEqual(relay.call_count, 1)
                self.assertEqual(relay.call_args[0][1], "/other/still.jpg")
                if "src=Main" not in url:
                    self.assertEqual(self.helper.GetWebcamStream().StatusCode, 404)
        self.session.request.assert_not_called()
        self.assertFalse(self.manager.QuickCamMap)


    def test_snapshot_only_camera_is_usable_and_disabled_cameras_stay_hidden(self):
        self.assertIsNone(self.discovery._TryToParseWebcamApiItem({"name": "Disabled", "enabled": False, "snapshot_url": "/still"}))
        self.assertIsNone(self.discovery._TryToParseWebcamApiItem({"name": "Empty"}))
        self.discover(stream_url="", snapshot_url="image.jpg", service="snapshot")
        result = HttpResult(200, {"Content-Type": "image/jpeg"}, "/image.jpg", False, fullBodyBuffer=Buffer(JPEG))
        with patch.object(OctoHttpRequest, "MakeHttpCall", return_value=result) as relay:
            self.assertEqual(self.helper.GetWebcamStream().StatusCode, 404)
            relay.assert_not_called()
            with self.helper.GetSnapshot() as snapshot:
                self.assertEqual(snapshot.FullBodyBuffer.Get(), JPEG)
            self.assertEqual(relay.call_args[0][1], "/image.jpg")


    def test_camera_streamer_and_u1_remain_supported(self):
        for u1 in (False, True):
            responses = [HttpResult(200, {"content-type": MULTIPART}, "", False)]
            if u1:
                responses.insert(0, HttpResult.Error(404, ""))
            with patch.object(OctoHttpRequest, "MakeHttpCall", side_effect=responses):
                cam = self.discover(stream_url="/webcam/webrtc", service="webrtc-camerastreamer", snapshot_url="/snapshot")
                self.assertEqual(cam.StreamUrl, "/webcam/stream.mjpg?fps=10" if u1 else "/webcam/stream")


    def test_viewers_share_verified_first_frame_and_one_connection(self):
        cam = self.discover(rotation=90)
        stream = response(MULTIPART, frame() * 2)
        closed = threading.Event()
        close = stream.close

        def closeStream():
            close()
            closed.set()

        stream.close = closeStream
        self.session.request.return_value = stream
        release = threading.Event()
        original = WebcamUtil.GetSnapshotFromStream

        def read(*args, **kwargs):
            if not kwargs["validateMultiStreamHeader"]:
                release.wait(5)
            return original(*args, **kwargs)

        # Hold the second frame until both viewers have received the first, then make
        # the capture loop observe idle timeout without leaving a background worker.
        with patch.object(WebcamUtil, "GetSnapshotFromStream", side_effect=read):
            try:
                with self.helper.GetWebcamStream() as first, self.helper.GetWebcamStream() as second:
                    for result in (first, second):
                        self.assertEqual(result.StatusCode, 200)
                        self.assertEqual(result.Headers["x-oe-webcam-transform"], "rotate=90 ")
                        self.assertIn(JPEG, result.GetCustomBodyStreamCallback().Get())
                    self.session.request.assert_called_once()
            finally:
                qc = self.manager.MjpegCandidates[cam]
                qc.LastImageRequestTimeSec = 0
                release.set()
                self.assertTrue(closed.wait(3))
            self.assertFalse(qc.ImageStreamCallbacks)
            self.assertTrue(stream.raw.closed)
