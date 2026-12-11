import logging
import unittest
from unittest.mock import call, patch

from requests import Response

from elegoo_cc2_octoeverywhere.elegoocc2apirouter import ElegooCc2ApiRouter
from octoeverywhere.buffer import Buffer
from octoeverywhere.compat import Compat
from octoeverywhere.httpsessions import HttpSessions
from octoeverywhere.interfaces import IApiRouteHandler
from octoeverywhere.octohttprequest import OctoHttpRequest
from octoeverywhere.Proto.PathTypes import PathTypes


def makeResponse(statusCode):
    response = Response()
    response.status_code = statusCode
    return response


class TestElegooCc2RelayRouting(unittest.TestCase):
    def setUp(self):
        for patcher in (
            patch.object(Compat, "_ApiRouterHandler", None),
            patch.multiple(OctoHttpRequest, LocalHostAddress="192.0.2.1", LocalOctoPrintPort=9001,
                           LocalHttpProxyPort=8080, LocalHttpProxyIsHttps=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        ElegooCc2ApiRouter.Init()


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
            getSession.return_value.request.side_effect = [makeResponse(404), makeResponse(200)]
            result = OctoHttpRequest.MakeHttpCall(logging.getLogger(__name__), "/status", PathTypes.Relative, "GET")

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


class TestElegooCc2FrontendPort(unittest.TestCase):
    def setUp(self):
        for patcher in (
            patch.object(Compat, "_ApiRouterHandler", None),
            patch.multiple(OctoHttpRequest, LocalHostAddress="192.0.2.1", LocalOctoPrintPort=9001,
                           LocalHttpProxyPort=8080, LocalHttpProxyIsHttps=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


    def test_unset_or_stock_port_keeps_the_stock_web_interface(self):
        for port in (None, 80, 0, 70000):
            with self.subTest(port=port):
                ElegooCc2ApiRouter.Init(port)
                router = Compat.GetApiRouterHandler()
                for path in ("/", "/index.html", "/api/status"):
                    self.assertIsNone(router.MapRelativePathToAbsolutePathIfNeeded(path, "http://"))
                self.assertEqual(OctoHttpRequest.GetLocalOctoPrintPort(), 80)


    def test_frontend_port_relays_the_web_interface(self):
        ElegooCc2ApiRouter.Init(8081)
        router = Compat.GetApiRouterHandler()
        for path in ("/", "/index.html", "/api/status?x=1", "/uploads", "/upload/other"):
            with self.subTest(path=path):
                self.assertEqual(router.MapRelativePathToAbsolutePathIfNeeded(path, "http://"), f"http://192.0.2.1:8081{path}")
        # The other listeners do not move.
        self.assertEqual(router.MapRelativePathToAbsolutePathIfNeeded("/", "ws://"), "ws://192.0.2.1:9001/")
        cameraPath = "/?action=stream&_t=1"
        self.assertEqual(router.MapRelativePathToAbsolutePathIfNeeded(cameraPath, "http://"), f"http://192.0.2.1:8080{cameraPath}")
        self.assertEqual(OctoHttpRequest.GetLocalOctoPrintPort(), 80)


    def test_frontend_port_keeps_uploads_on_the_file_api(self):
        ElegooCc2ApiRouter.Init(8081)
        router = Compat.GetApiRouterHandler()
        for path in ("/upload", "/upload?offset=4"):
            with self.subTest(path=path):
                self.assertIsNone(router.MapRelativePathToAbsolutePathIfNeeded(path, "http://"))
        with patch.object(HttpSessions, "GetSession") as getSession:
            request = getSession.return_value.request
            request.return_value = makeResponse(200)
            OctoHttpRequest.MakeHttpCall(logging.getLogger(__name__), "/upload?offset=4", PathTypes.Relative, "PUT", data=Buffer(b"G28\n"))
        self.assertEqual(request.call_args[0], ("PUT", "http://192.0.2.1:80/upload?offset=4"))


    def test_frontend_port_request_goes_to_the_frontend_without_fallback(self):
        ElegooCc2ApiRouter.Init(8081)
        with patch.object(HttpSessions, "GetSession") as getSession:
            getSession.return_value.request.side_effect = [makeResponse(404), makeResponse(200)]
            result = OctoHttpRequest.MakeHttpCall(logging.getLogger(__name__), "/", PathTypes.Relative, "GET")
        self.assertEqual(result.StatusCode, 404)
        self.assertEqual(getSession.call_args_list, [call("http://192.0.2.1:8081/")])
