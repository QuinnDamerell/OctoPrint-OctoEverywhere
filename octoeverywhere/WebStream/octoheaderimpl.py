import logging
from enum import Enum
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from ..compat import Compat
from ..sentry import Sentry
from ..httpheaderpolicy import HttpHeaderPolicy
from ..octostreammsgbuilder import OctoStreamMsgBuilder
from ..octohttprequest import OctoHttpRequest

from ..Proto.PathTypes import PathTypes
from ..Proto.HttpInitialContext import HttpInitialContext


# Indicates the base protocol, not if it's secure or not.
class BaseProtocol(Enum):
    Http = 1
    WebSocket = 2


class InvalidAbsoluteUrlError(ValueError):
    """An invalid client URL should fail only its own HTTP stream."""


class HeaderHelper:

    c_xForwardedForProtoHeaderName = "X-Forwarded-Proto"
    c_xForwardedForHostHeaderName = "X-Forwarded-Host"
    c_xForwardedForForHeaderName = "X-Forwarded-For"

    # Called by slipstream and the main http class to gather and add required headers.
    @staticmethod
    def GatherRequestHeaders(logger:logging.Logger, httpInitialContext:Optional[HttpInitialContext], protocol:BaseProtocol) -> Dict[str, str]:

        # Get the correct host address for this request type.
        hostAddress = HeaderHelper._HostHostAddress(logger, httpInitialContext)

        # Get the count of headers in the message.
        sendHeaders:Dict[str,str] = {}
        if httpInitialContext is not None:
            octoHostBytes = httpInitialContext.OctoHost()
            if octoHostBytes is None:
                raise Exception("Http headers found no OctoHost in http initial context.")
            hostStr = OctoStreamMsgBuilder.BytesToString(octoHostBytes)
            if hostStr is None or len(hostStr) == 0:
                raise Exception("Http headers found an empty Host in http initial context.")

            # A frontend on a different port can require that port in the Host header as well.
            # Only translate the origin of our own relay page. A cross-site request still needs
            # to look cross-site to the frontend so it can reject it.
            relayOrigin = None
            apiRouter = Compat.GetApiRouterHandler()
            if apiRouter is not None and protocol == BaseProtocol.Http:
                frontendHost = apiRouter.GetHttpHostHeader(httpInitialContext)
                if frontendHost is not None:
                    hostAddress = frontendHost
                    relayOrigin = "https://" + hostStr.lower()

            requestHeaders:List[Tuple[str, str]] = []
            headersLen = httpInitialContext.HeadersLength()
            # Convert each header and fix them up.
            i = 0
            while i < headersLen:
                # Get the header
                header = httpInitialContext.Headers(i)
                i += 1
                if header is None:
                    logger.warning("GatherRequestHeaders found a null header.")
                    continue

                # Get the values & validate
                # These Key() and Value() calls are relatively what expensive, so we only call them once.
                name = OctoStreamMsgBuilder.BytesToString(header.Key())
                value = OctoStreamMsgBuilder.BytesToString(header.Value())
                if name is None or value is None:
                    logger.warning("GatherRequestHeaders found a header that has a null name or value.")
                    continue
                if not HttpHeaderPolicy.IsValidHeader(name, value):
                    logger.warning("GatherRequestHeaders ignored an invalid HTTP header.")
                    continue
                requestHeaders.append((name, value))

            excludedHeaders = HttpHeaderPolicy.GetHopByHopHeaderNames(requestHeaders)
            for name, value in requestHeaders:
                lowerName = name.lower()

                if lowerName in excludedHeaders or lowerName == "content-length":
                    # requests computes framing from the finalized upload body on this HTTP leg.
                    # Trailer fields are not carried by the relay protocol.
                    continue

                if lowerName == "accept-encoding":
                    # Request unencoded local responses; compression belongs to the OctoEverywhere tunnel.
                    # Cloudflare asks origins for br/gzip to save origin-to-edge bandwidth. Our origin
                    # hop is the local network, where bandwidth is free and the home device's CPU is
                    # the scarce resource, so we take identity and compress once for the tunnel.
                    continue

                # Filter out headers we don't want to send.
                if lowerName == "upgrade-insecure-requests":
                    # We don't support https over the local host.
                    continue
                if lowerName == "x-forwarded-for":
                    # We should never send these to OctoPrint, or it will detect the IP as external and show
                    # the external connection warning.
                    continue
                if lowerName == "x-real-ip":
                    # We should never send these to OctoPrint, or it will detect the IP as external and show
                    # the external connection warning.
                    continue
                if lowerName == "x-original-proto":
                    # There's no need to send this as well.
                    continue

                # Update any headers we need to for the local call.
                if lowerName == "host" :
                    value = hostAddress
                if lowerName == "referer" or lowerName == "origin":
                    if relayOrigin is None or value.lower() == relayOrigin:
                        value = "http://" + hostAddress
                    elif lowerName == "referer" and value.lower().startswith(relayOrigin + "/"):
                        value = "http://" + hostAddress + value[len(relayOrigin):]

                # Add the header. (use the original case)
                sendHeaders[name] = value

            # X-Forwarded-Host tells the local web server the public hostname and port so it can
            # build URLs and redirects. This must stay the public hostname even if we changed Host above.
            # Note that the function CorrectLocationResponseHeaderIfNeeded below depends upon this header!
            sendHeaders[HeaderHelper.c_xForwardedForHostHeaderName] = hostStr
            # TODO - For now we can't set this, because it seems to break some setups.
            # ip = httpInitialContext.ForwardedForIp()
            # if ip is None:
            #     raise Exception("Http headers found no ForwardedForIp in http initial context.")
            # ipStr = StreamMsgBuilder.BytesToString(ip)
            # if ipStr is None or len(ipStr) == 0:
            #     raise Exception("Http headers found an empty ForwardedForIp in http initial context.")
            # sendHeaders[HeaderHelper.c_xForwardedForForHeaderName] = ipStr

        # This tells the OctoPrint web server the client is connected to the proxy via the proper protocol.
        # Since this is our service, it will always be secure (https or wss)
        #
        # Note that the function CorrectLocationResponseHeaderIfNeeded below depends upon this header!
        if protocol == BaseProtocol.Http:
            sendHeaders[HeaderHelper.c_xForwardedForProtoHeaderName] = "https"
        elif protocol == BaseProtocol.WebSocket:
            sendHeaders[HeaderHelper.c_xForwardedForProtoHeaderName] = "wss"
        else:
            logger.error("GatherRequestHeaders was sent a protocol it doesn't know! "+str(protocol))

        # Set this explicitly so requests cannot advertise its own compression preferences.
        sendHeaders["Accept-Encoding"] = "identity"
        return sendHeaders


    # Determine the host address.
    # If this is an absolute URL, we need to use the host from the URL.
    @staticmethod
    def _HostHostAddress(logger:logging.Logger, httpInitialContext:Optional[HttpInitialContext]) -> str:

        # Start with the default host address for this device.
        # If we can't get the path type, we use it.
        hostAddress = OctoHttpRequest.GetLocalhostAddress()
        if httpInitialContext is None:
            return hostAddress

        pathType = httpInitialContext.PathType()
        if pathType != PathTypes.Absolute:
            return hostAddress

        # Parse only absolute targets. A query or credentials must never become
        # part of Host, and :8080 is a different port from :80.
        absoluteUrl = OctoStreamMsgBuilder.BytesToString(httpInitialContext.Path())
        if not absoluteUrl or absoluteUrl[0].isspace() or any(c in absoluteUrl for c in "\r\n\t"):
            raise InvalidAbsoluteUrlError()
        try:
            target = urlsplit(absoluteUrl)
            port = target.port  # Also validates the port range and syntax.
            host = target.hostname
            if not host or target.scheme not in ("http", "https", "ws", "wss"):
                raise ValueError()
            authority = target.netloc.rsplit("@", 1)[-1]
            if "\\" in target.netloc or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in authority):
                raise ValueError()
            if port == 0 or authority.endswith(":"):
                raise ValueError()
            if "[" in authority:
                # urlsplit validates the IPv6 literal but may accept junk after ']'.
                literal = authority if port is None else authority.rsplit(":", 1)[0]
                if not literal.startswith("[") or not literal.endswith("]"):
                    raise ValueError()
                host = literal
            elif not host.isascii():
                host = host.encode("idna").decode("ascii")
        except ValueError as e:
            raise InvalidAbsoluteUrlError() from e

        defaultPort = 443 if target.scheme in ("https", "wss") else 80
        if port is not None and port != defaultPort:
            return f"{host}:{port}"
        return host


    # Called only for websockets to get headers.
    @staticmethod
    def GatherWebsocketRequestHeaders(logger:logging.Logger, httpInitialContext:HttpInitialContext) -> Dict[str, str]:
        # Get the count of headers in the message.
        headersLen = httpInitialContext.HeadersLength()

        i = 0
        sendHeaders:Dict[str,str] = {}
        while i < headersLen:
            # Get the header
            header = httpInitialContext.Headers(i)
            i += 1
            if header is None:
                logger.warning("GatherWebsocketRequestHeaders found a null header.")
                continue

            # Get the values & validate
            name = OctoStreamMsgBuilder.BytesToString(header.Key())
            value = OctoStreamMsgBuilder.BytesToString(header.Value())
            if name is None or value is None:
                logger.warning("GatherWebsocketRequestHeaders found a header that has a null name or value.")
                continue
            lowerName = name.lower()

            # Right now we only allow a subset of headers. Some headers seem to break the websocket servers, so we only allow the ones
            # we know we need.
            if lowerName.startswith("x-api-key"):
                sendHeaders[name] = value
            elif lowerName == "cookie":
                sendHeaders[name] = value

        return sendHeaders


    # Given an httpInitialContext returns if there are any web socket subprotocols being asked for.
    @staticmethod
    def GetWebSocketSubProtocols(logger:logging.Logger, httpInitialContext:HttpInitialContext) -> Optional[List[str]]:
        # Get the count of headers in the message.
        headersLen = httpInitialContext.HeadersLength()
        i = 0
        while i < headersLen:
            # Get the header
            header = httpInitialContext.Headers(i)
            i += 1
            if header is None:
                logger.warning("GetWebSocketSubProtocols found a null header.")
                continue

            # Check if it's the protocol headers\
            name = OctoStreamMsgBuilder.BytesToString(header.Key())
            if name is None:
                logger.warning("GetWebSocketSubProtocols found a header that has a null name.")
                continue
            lowerName = name.lower()
            if lowerName == "sec-websocket-protocol":
                valueList = OctoStreamMsgBuilder.BytesToString(header.Value())
                if valueList is None:
                    logger.warning("GetWebSocketSubProtocols found a header that has a null name.")
                    return None
                return valueList.split(",")
        return None


    # We have noticed that some proxy servers aren't setup correctly to forward the x-forwarded-for and such headers.
    # So when the web server responds back with a 301 or 302, the location header might not have the correct hostname, instead an ip like 127.0.0.1.
    #
    # This function must return the location value string again, either corrected or not.
    @staticmethod
    def CorrectLocationResponseHeaderIfNeeded(logger:logging.Logger, requestUri:str, locationValue:str, sendHeaders:Dict[str, str]) -> str:
        # The sendHeaders is an dict that was generated by GatherRequestHeaders and were used to send the request.

        # Make sure the location is http(s) or ws(s), since that's all we deal with right now.
        if locationValue.lower().startswith("http") is False and locationValue.lower().startswith("ws"):
            logger.warning("CorrectLocationResponseHeaderIfNeeded got a location string that wasn't http(s) or ws(s). "+locationValue)
            return locationValue

        # Check if we have a X-Forwarded-Host. If we don't, we can't do anything, because we don't know the host to replace.
        if (HeaderHelper.c_xForwardedForHostHeaderName in sendHeaders) is False:
            logger.warning("CorrectLocationResponseHeaderIfNeeded got a location header, but no X-Forwarded-Host header was set.")
            return locationValue
        # Check if we have a X-Forwarded-Proto. If we don't, we can't do anything, because we don't know the proto to replace.
        if (HeaderHelper.c_xForwardedForProtoHeaderName in sendHeaders) is False:
            logger.warning("CorrectLocationResponseHeaderIfNeeded got a location header, but no X-Forwarded-Proto header was set.")
            return locationValue

        # Build what the start of the URL should be.
        # Ex https://test.octoeverywhere.com
        # Note, there should be no trailing /
        urlStart = sendHeaders[HeaderHelper.c_xForwardedForProtoHeaderName] + "://" + sendHeaders[HeaderHelper.c_xForwardedForHostHeaderName]

        try:
            # Parse the existing URL to get the path.
            # pylint: disable=import-outside-toplevel
            from urllib.parse import urlparse
            r = urlparse(locationValue)

            # If the redirect starts with ./ it's referencing the current uri path.
            # For example, if the request uri was https://test.com/hello/world and the redirect is ./overhere?test=1
            # The correct URI is https://test.com/hello/world/overhere?test=1
            path = r.path
            if path.startswith("./"):
                # Parse the request uri to pull the path out.
                ogUri = urlparse(requestUri)
                path = ogUri.path
                # Ensure the path starts with a /
                if path.startswith("/") is False:
                    path += "/"
                # Append the redirect path, but not the ./
                if len(r.path) > 2:
                    path += r.path[2:]

            # Return the new URL
            # The path value will start with a / if there was one in the original path.
            # If there was no slash (http://octoeverywhere.com) path is an empty string.
            # If there is no query string, it's an empty string as well.
            correctedUrl = urlStart + r.path
            correctedUrl = urlStart + path
            if len(r.query) > 0:
                correctedUrl += "?" + r.query

            logger.info("We corrected a response location header "+locationValue+" -> "+correctedUrl)
            return correctedUrl

        except Exception as e:
            Sentry.OnException("CorrectLocationResponseHeaderIfNeeded failed to parse location url "+locationValue, e)
            return locationValue
