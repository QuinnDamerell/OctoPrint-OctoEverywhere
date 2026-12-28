import io
import logging
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

from requests import Response

from docker_octoeverywhere.ElegooCc2Bootstrap import ElegooCc2Bootstrap
from elegoo_cc2_octoeverywhere.elegoocc2apirouter import ElegooCc2ApiRouter
from elegoo_cc2_octoeverywhere.elegoocc2host import ElegooCc2Host
from linux_host.config import Config
from octoeverywhere.buffer import Buffer
from octoeverywhere.compat import Compat
from octoeverywhere.httpsessions import HttpSessions
from octoeverywhere.interfaces import IApiRouteHandler
from octoeverywhere.octohttprequest import OctoHttpRequest
from octoeverywhere.Proto.PathTypes import PathTypes
from octoeverywhere.WebStream.octoheaderimpl import BaseProtocol, HeaderHelper
from tests.test_http_encoding_negotiation import MakeEncodingContext


def makeResponse(statusCode):
    response = Response()
    response.raw = io.BytesIO()
    response.status_code = statusCode
    return response


class TestElegooCc2RelayRouting(unittest.TestCase):
    def setUp(self):
        for patcher in (
            patch.object(Compat, "_ApiRouterHandler", None),
            patch.object(Compat, "_RelayWebcamStreamDetector", None),
            patch.multiple(OctoHttpRequest, LocalHostAddress="192.0.2.1", LocalOctoPrintPort=9001,
                           LocalHttpProxyPort=8080, LocalHttpProxyIsHttps=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        ElegooCc2ApiRouter.Init()


    def _SetupRelay(self, port):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        host = ElegooCc2Host.__new__(ElegooCc2Host)
        host.Logger = logging.getLogger(__name__)
        host.Config = Config(folder.name)
        host.Config.SetStr(Config.SectionElegoo, Config.ElegooCc2AccessCode, "test-code")
        host.Config.SetStr(Config.SectionElegoo, Config.ElegooCc2PrinterSn, "test-sn")
        host.Config.SetStr(Config.RelaySection, Config.RelayFrontEndPortKey, port)
        return host._SetupRelay()


    def test_stock_and_invalid_ports_keep_the_bundled_dashboard(self):
        for port in (None, "80", "-1", "0", "65536", "bad"):
            with self.subTest(port=port):
                self.assertEqual(self._SetupRelay(port), {"access_code": "test-code", "sn": "test-sn"})
                self.assertIsNone(Compat.GetApiRouterHandler().MapRelativePathToAbsolutePathIfNeeded("/", "http://"))


    def test_custom_frontend_uses_the_current_printer_address_and_doesnt_retry(self):
        self.assertEqual(self._SetupRelay("8081"), {"custom_frontend": "1"})
        OctoHttpRequest.SetLocalHostAddress("192.0.2.2")
        for path in ("/", "/index.html", "/api/version?test=1", "/api/files/local", "/uploads", "/upload/other"):
            with self.subTest(path=path), patch.object(HttpSessions, "GetSession") as getSession:
                request = getSession.return_value.request
                request.side_effect = [makeResponse(404), makeResponse(200)]
                result = OctoHttpRequest.MakeHttpCall(logging.getLogger(__name__), path, PathTypes.Relative, "GET")
                self.assertEqual(result.StatusCode, 404)
                request.assert_called_once()
                getSession.assert_called_once_with(f"http://192.0.2.2:8081{path}")


    def test_custom_frontend_keeps_the_file_api_camera_and_mqtt_on_their_own_ports(self):
        self._SetupRelay("8081")
        router = Compat.GetApiRouterHandler()
        for operation in ("/upload", "/download"):
            for storage in ("", "/sdcard", "/udisk"):
                path = operation + storage + "?file_name=test.gcode"
                with self.subTest(path=path), patch.object(HttpSessions, "GetSession") as getSession:
                    getSession.return_value.request.return_value = makeResponse(200)
                    method = "PUT" if operation == "/upload" else "GET"
                    OctoHttpRequest.MakeHttpCall(logging.getLogger(__name__), path, PathTypes.Relative, method)
                    getSession.assert_called_once_with("http://192.0.2.1:80" + path)
                    self.assertIsNone(router.GetHttpHostHeader(MakeEncodingContext([], path)))
        self.assertEqual(router.MapRelativePathToAbsolutePathIfNeeded("/", "ws://"), "ws://192.0.2.1:9001/")
        self.assertEqual(router.MapRelativePathToAbsolutePathIfNeeded("/?action=stream", "http://"), "http://192.0.2.1:8080/?action=stream")


    def test_custom_frontend_only_translates_our_own_origin(self):
        self._SetupRelay("8081")
        host = "fixture.octoeverywhere.io"
        for origin in ("https://" + host, "https://" + host + ".example.org", "null"):
            with self.subTest(origin=origin):
                context = MakeEncodingContext([("Host", host), ("Origin", origin), ("Referer", origin + "/files"),
                                               ("Sec-Fetch-Site", "cross-site"), ("X-CC2-Request", "1")], "/api/version")
                headers = HeaderHelper.GatherRequestHeaders(logging.getLogger(__name__), context, BaseProtocol.Http)
                expected = "http://192.0.2.1:8081" if origin == "https://" + host else origin
                self.assertEqual(headers["Host"], "192.0.2.1:8081")
                self.assertEqual(headers["Origin"], expected)
                self.assertEqual(headers["Referer"], expected + "/files")
                self.assertEqual(headers["X-Forwarded-Host"], host)
                self.assertEqual(headers["Sec-Fetch-Site"], "cross-site")
                self.assertEqual(headers["X-CC2-Request"], "1")


    def test_custom_frontend_camera_doesnt_intercept_the_printer_state_api(self):
        self._SetupRelay("8081")
        detector = Compat.GetRelayWebcamStreamDetector()
        for path, expected in (("/camera/?t=1", "oe-webcamstream"), ("/camera/?snapshot=1", "oe-snapshot"),
                               ("/video", "oe-webcamstream"), ("/snapshot", "oe-snapshot"),
                               ("/api/snapshot", None), ("/api/camera/claim", None), ("/files?name=/video", None)):
            with self.subTest(path=path):
                headers = {}
                detector.OnIncomingRelayRequest(path, headers)
                self.assertEqual(headers, {expected: "true"} if expected else {})


    @unittest.skipIf(os.name == "nt", "The Linux installer uses the pwd module.")
    def test_installer_keeps_a_custom_cc2_port_but_doesnt_reuse_the_cc1_port(self):
        from py_installer.ConfigHelper import ConfigHelper
        from py_installer.Context import ElegooPrinterProtocols
        from py_installer.Frontend import Frontend

        with tempfile.TemporaryDirectory() as folder:
            context = SimpleNamespace(ConfigFolder=folder, IsBambuSetup=False, IsElegooSetup=True,
                                      ElegooPrinterProtocol=ElegooPrinterProtocols.Cc1)
            ConfigHelper.WriteElegooDetails(context, "test-mac")
            Frontend().DoFrontendSetup(context)
            self.assertEqual(ConfigHelper.TryToGetFrontendDetails(context)[0], "3030")
            context.ElegooPrinterProtocol = ElegooPrinterProtocols.Cc2
            ConfigHelper.WriteElegooCc2Details(context, "test-code", "test-sn")
            Frontend().DoFrontendSetup(context)
            self.assertEqual(ConfigHelper.TryToGetFrontendDetails(context)[0], "80")
            ConfigHelper.WriteFrontendDetails(context, "8081", None)
            Frontend().DoFrontendSetup(context)
            self.assertEqual(ConfigHelper.TryToGetFrontendDetails(context)[0], "8081")


    def test_docker_frontend_port_doesnt_change_the_mqtt_port(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"PRINTER_IP": "192.0.2.1", "ACCESS_CODE": "test-code"}, clear=True):
            config = Config(folder)
            config.SetStr(Config.SectionElegoo, Config.ElegooPrinterProtocol, Config.ElegooPrinterProtocolCc1)
            config.SetStr(Config.RelaySection, Config.RelayFrontEndPortKey, "3030")
            ElegooCc2Bootstrap.Bootstrap(logging.getLogger(__name__), config)
            self.assertEqual(config.GetInt(Config.RelaySection, Config.RelayFrontEndPortKey, None), 80)
            with patch.dict(os.environ, {"WEBSERVER_PORT": "8081"}):
                ElegooCc2Bootstrap.Bootstrap(logging.getLogger(__name__), config)
            ElegooCc2Bootstrap.Bootstrap(logging.getLogger(__name__), config)
            self.assertEqual(config.GetInt(Config.RelaySection, Config.RelayFrontEndPortKey, None), 8081)
            self.assertEqual(config.GetInt(Config.SectionCompanion, Config.CompanionKeyPort, None), 1883)


    def test_upload_chunk_goes_directly_to_the_file_api(self):
        path = "/upload?offset=4"
        chunk = b"G28\n"
        headers = {"Content-Range": "bytes 4-7/8", "Content-Type": "application/octet-stream"}
        with patch.object(HttpSessions, "GetSession") as getSession:
            request = getSession.return_value.request
            request.return_value = makeResponse(200)
            OctoHttpRequest.MakeHttpCall(logging.getLogger(__name__), path, PathTypes.Relative, "PUT", headers, Buffer(chunk))

        request.assert_called_once()
        args, kwargs = request.call_args
        self.assertEqual(args, ("PUT", "http://192.0.2.1:80/upload?offset=4"))
        self.assertEqual(kwargs["headers"]["Content-Range"], "bytes 4-7/8")
        self.assertEqual(kwargs["data"], chunk)
        self.assertEqual(OctoHttpRequest.GetLocalHttpProxyPort(), 80)


    def test_upload_404_is_returned_without_replaying_the_chunk(self):
        with patch.object(HttpSessions, "GetSession") as getSession:
            request = getSession.return_value.request
            request.side_effect = [makeResponse(404), makeResponse(200)]
            result = OctoHttpRequest.MakeHttpCall(logging.getLogger(__name__), "/upload", PathTypes.Relative, "PUT", data=Buffer(b"G28\n"))

        self.assertEqual(result.StatusCode, 404)
        request.assert_called_once()
        getSession.assert_called_once_with("http://192.0.2.1:80/upload")


    def test_router_default_still_falls_back_to_the_proxy_after_a_404(self):
        class DefaultRouter(IApiRouteHandler):
            def MapRelativePathToAbsolutePathIfNeeded(self, relativeUrl, protocol):
                return None

        Compat.SetApiRouterHandler(DefaultRouter())
        OctoHttpRequest.SetLocalHttpProxyPort(8081)
        with patch.object(HttpSessions, "GetSession") as getSession:
            original = makeResponse(404)
            fallback = makeResponse(200)
            getSession.return_value.request.side_effect = [original, fallback]
            result = OctoHttpRequest.MakeHttpCall(logging.getLogger(__name__), "/status", PathTypes.Relative, "GET")

        self.assertTrue(original.raw.closed)
        self.assertFalse(fallback.raw.closed)
        result.Free()
        self.assertTrue(fallback.raw.closed)

        self.assertEqual(result.StatusCode, 200)
        self.assertEqual(getSession.call_args_list, [call("http://192.0.2.1:80/status"), call("http://192.0.2.1:8081/status")])


    def test_websocket_and_camera_follow_the_printer_address(self):
        router = Compat.GetApiRouterHandler()
        for address in ("192.0.2.1", "192.0.2.2"):
            with self.subTest(address=address):
                OctoHttpRequest.SetLocalHostAddress(address)
                self.assertEqual(router.MapRelativePathToAbsolutePathIfNeeded("/", "ws://"), f"ws://{address}:9001/")
                cameraPath = "/?_t=1700000000&action=stream"
                self.assertEqual(router.MapRelativePathToAbsolutePathIfNeeded(cameraPath, "http://"), f"http://{address}:8080{cameraPath}")


    def test_only_the_root_stream_action_selects_the_camera(self):
        router = Compat.GetApiRouterHandler()
        for path in ("/upload?action=stream", "/?action=streaming", "/?comment=action%3Dstream"):
            with self.subTest(path=path):
                self.assertIsNone(router.MapRelativePathToAbsolutePathIfNeeded(path, "http://"))
