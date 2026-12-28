import time
import logging
from typing import Any, List, Optional, Tuple

import requests
import urllib3
import octoflatbuffers

from .uploadbody import UploadBody
from .octoheaderimpl import HeaderHelper, InvalidAbsoluteUrlError
from .octoheaderimpl import BaseProtocol
from ..octohttprequest import OctoHttpRequest
from ..octostreammsgbuilder import OctoStreamMsgBuilder
from ..Webcam.webcamhelper import WebcamHelper
from ..commandhandler import CommandHandler
from ..compression import Compression, CompressionContext
from ..memorymanager import MemoryManager
from ..sentry import Sentry
from ..compat import Compat
from ..Proto import HttpHeader
from ..Proto import WebStreamMsg
from ..Proto import MessageContext
from ..Proto import HttpInitialContext
from ..Proto import DataCompression
from ..Proto import OeAuthAllowed
from ..Proto.PathTypes import PathTypes
from ..interfaces import IWebStream
from ..buffer import Buffer, BufferOrNone
from ..streamreadhelper import StreamReadHelper
from ..httpstreamaccumulationreader import HttpBodyReadError, HttpStreamAccumulationReader
from ..httpresult import HttpResult, HttpResultOrNone
from ..httpheaderpolicy import HttpHeaderPolicy


# A wrapper that allows us to pass around a ref to the per message builder object.
class MsgBuilderContext:

    # From testing, beyond the dynamic size of the send buffer, the rest of the overhead is from 500-2000 bytes.
    # This overhead does include some dynamic things, like the return headers, and other random values.
    # It's way better to be over the size than under, since if we are under the buffer will resize, double in size, and do a copy.
    # Thus, we allocate 10k bytes for the overhead, which should be more than enough.
    c_MsgStreamOverheadSize = 1024 * 10

    def __init__(self):
        self.Builder:Optional[octoflatbuffers.Builder] = None

    def CreateBuilder(self, knownBodySizeBytes = 0):
        self.Builder = octoflatbuffers.Builder(knownBodySizeBytes + self.c_MsgStreamOverheadSize)


#
# A helper object that handles http request for the web stream system.
#
# The helper can close the stream by calling close directly on the WebStream object
# or by returning true from `IncomingServerMessage`
#
class OctoWebStreamHttpHelper:

    # Called by the main socket thread so this should be quick!
    def __init__(self, streamId:int, logger:logging.Logger, webStream:IWebStream, webStreamOpenMsg:WebStreamMsg.WebStreamMsg, openedTime:float) -> None:
        self.Id = streamId
        self.Logger = logger
        self.WebStream = webStream
        self.WebStreamOpenMsg = webStreamOpenMsg
        self.IsClosed = False
        self.OpenedTime = openedTime
        self.CompressionContext = CompressionContext(self.Logger)

        # Vars for response reading
        self.BodyReadTempBuffer:Optional[Buffer] = None
        self.BodyReadUseReadInto = True
        self.BodyReadContentFallbackOffset = 0
        self.ChunkedBodyHasNoContentLengthHeaders = False
        self.CompressionType:Optional[int] = None
        self.CompressionTimeSec = -1
        self.MissingBoundaryWarningCounter = 0
        self.IsUsingFullBodyBuffer = False
        self.IsUsingCustomBodyStreamCallbacks = False

        # This is our fallback reader for body streams that have unknown lengths.
        # If this is not None, we are doing the unknown body read. Then the rest of the body reads must use this same system.
        self.HttpStreamAccumulationReader:Optional[HttpStreamAccumulationReader] = None

        # The response whose body is being sent. If the accumulation reader above isn't used, this stream's thread reads the body directly,
        # and Close() uses this to wake it up.
        self.ResponseBeingRead:Optional[requests.Response] = None

        # Perf stats
        self.BodyReadTimeSec = 0.0
        self.ServiceUploadTimeSec = 0.0
        self.BodyReadTimeHighWaterMarkSec = 0.0
        self.ServiceUploadTimeHighWaterMarkSec = 0.0

        # Used to keep track of multipart read rates, aka webcam streaming fps.
        # A value of 0 means there's no current read rate.
        self.MultipartReadsPerSecond = 0
        self.MultipartReadsPerSecondCounter = 0
        self.MultipartReadTimestampSec = 0.0
        self.MultipartFrameBytesRemaining = 0

        # In the open message, this value might exist, which would indicate
        # we know the full data size of the data that's being uploaded.
        # If it doesn't exist, either there is no upload payload or we don't
        # know how large the payload is.
        fullStreamUploadSize:Optional[int] = int(webStreamOpenMsg.FullStreamDataSize())
        if fullStreamUploadSize <= 0:
            fullStreamUploadSize = None
        self.UploadBody = UploadBody(self.Logger, self.Id, fullStreamUploadSize, self.CompressionContext)


    # When close is called, all http operations should be shutdown.
    # IMPORTANT NOTE - This function should not block and must be quick, as it will block the entire main websocket connection.
    def Close(self) -> None:
        # Set the flag so all of the looping http operations will stop.
        self.IsClosed = True

        # Important! If we are doing a stream accumulation read, we need to call close on it
        # to close the http body and let the main executeHttpRequest thread return.
        # WE CAN NOT BLOCK IN THIS FUNCTION OR THE MAIN WEBSOCKET WILL BE HUNG.
        if self.HttpStreamAccumulationReader is not None:
            self.HttpStreamAccumulationReader.CloseAsync()
        elif self.ResponseBeingRead is not None:
            # Otherwise, the stream thread might be blocked reading the body itself, for example from a webcam that stopped sending frames.
            # Wake it up, or it will hold on to the thread and socket until the read timeout. This doesn't block, and does nothing if the body is already done.
            StreamReadHelper.InterruptRead(self.ResponseBeingRead.raw)

        # Ensure the upload body is cleaned up.
        # If the message thread is still appending, finalizing, or using the upload, the body will clean up once it's done.
        self.UploadBody.Close()


    # Called when a new message has arrived for this stream from the server.
    # This function should throw on critical errors, that will reset the connection.
    # Returning true will case the websocket to close on return.
    def IncomingServerMessage(self, webStreamMsg:WebStreamMsg.WebStreamMsg) -> bool:

        # Note this is called on a single thread and will always handle messages
        # in order as they were sent.

        # This http call might have data sent to us in multiple messages.
        # If this message has data, put it into our buffer.
        if webStreamMsg.DataLength() > 0:
            # Copy this upload data from the message.
            self.UploadBody.AppendMessage(webStreamMsg)

        # If the data is done flag is set, that indicates that
        # the full upload buffer has been transmitted.
        if webStreamMsg.IsDataTransmissionDone():
            # Do the request. This will block this thread until it's done and the entire response is sent.
            # Finalizing compressed uploads also uses this context, so clean it up even if we close during finalize.
            with self.CompressionContext:
                try:
                    # Finalize returns False if the stream closed while the upload was being received or finalized.
                    if self.UploadBody.Finalize() is False or self.IsClosed:
                        return True
                    self.executeHttpRequest()
                finally:
                    # Once finalized, this thread owns the upload body, so it must always release it.
                    self.UploadBody.Cleanup()

            # Return true since this stream is now done
            return True

        # Return false since there should be more to this stream.
        return False


    # This function either needs to throw (which will restart the entire connection)
    # or return a WebStreamMsg, or close the web stream. Otherwise the server will be waiting for it
    # for until it hits a timeout.
    # For errors
    #   - If it's a octo protocol error or missing protocol data, throw to take down the entire OctoStream connection
    #   - For request errors, this logic should close the stream without sending back a response, which will make the server
    #     generate an error.
    def executeHttpRequest(self) -> None:
        requestExecutionStart = time.time()
        try:
            # Validate
            if self.WebStreamOpenMsg is None:
                raise Exception("ExecuteHttpRequest but there is no open message")
            # Make sure if there was a defined upload size, we have all of the data.
            if self.UploadBody.KnownFullUploadSizeBytes is not None:
                if self.UploadBody.UploadBytesReceivedSoFar != self.UploadBody.KnownFullUploadSizeBytes:
                    raise Exception("Http request tried to execute, but we haven't gotten all of the upload payload. Total:"+str(self.UploadBody.KnownFullUploadSizeBytes)+"; rec so far:"+str(self.UploadBody.UploadBytesReceivedSoFar))

            # Get the initial context
            httpInitialContext = self.WebStreamOpenMsg.HttpInitialContext()
            if httpInitialContext is None:
                self.Logger.error(self.getLogMsgPrefix()+ " request open message had no initial context.")
                raise Exception("Http request open message had no initial context")

            # Older services may mark an invalid address as absolute. Never
            # substitute the default host or turn a bad target into a session error.
            try:
                sendHeaders = HeaderHelper.GatherRequestHeaders(self.Logger, httpInitialContext, BaseProtocol.Http)
            except InvalidAbsoluteUrlError:
                self.Logger.info(self.getLogMsgPrefix() + "Invalid absolute request URL.")
                self.WebStream.SetClosedDueToFailedRequestConnection()
                self.WebStream.Close()
                return

            # Figure out if this is a special OctoEverywhere Auth call.
            isOeAuthCall = httpInitialContext.UseOctoeverywhereAuth() == OeAuthAllowed.OeAuthAllowed.Allow
            localAuthHelper = Compat.GetLocalAuth()
            if isOeAuthCall and localAuthHelper is not None:
                # If so and this platform supports local auth, add the auth header.
                localAuthHelper.AddAuthHeader(sendHeaders)

            # Find the method
            method = OctoStreamMsgBuilder.BytesToString(httpInitialContext.Method())
            if method is None:
                self.Logger.error(self.getLogMsgPrefix()+" request had a None method type.")
                raise Exception("Http request had a None method type")

            # Before we make the request, make sure we shouldn't defer for a high pri request
            self.checkForDelayIfNotHighPri()

            # Before we handle the request, see if this is a webcam stream request we need to handle specially.
            relayWebcamStreamDetector = Compat.GetRelayWebcamStreamDetector()
            if relayWebcamStreamDetector is not None:
                relativeOrAbsolutePath = OctoStreamMsgBuilder.BytesToString(httpInitialContext.Path())
                if relativeOrAbsolutePath is None:
                    raise Exception("Http request had a None path when trying to detect a webcam stream.")
                # If needed, this will update the send headers to make it look like an oracle stream or snapshot request.
                relayWebcamStreamDetector.OnIncomingRelayRequest(relativeOrAbsolutePath, sendHeaders)

            # Check for some special case requests before we handle the request as normal.
            #
            # 1) An oracle snapshot or webcam stream request. In this case the WebCamHelper class will handle the request.
            # 2) If the request is a OctoStreamCommand, the CommandHandler will handle the request.
            # 3) Finally, check if the request is cached in Slipstream.
            octoHttpResult:HttpResultOrNone = None
            isFromCache = False
            if WebcamHelper.Get().IsSnapshotOrWebcamStreamOracleRequest(sendHeaders):
                octoHttpResult = WebcamHelper.Get().MakeSnapshotOrWebcamStreamRequest(httpInitialContext, method, sendHeaders, self.UploadBody)
            # If this is a special command for OctoEverywhere, we handle it differently.
            elif CommandHandler.Get().IsCommandRequest(httpInitialContext):
                # This HandleCommand wil return a mock  OctoHttpResult, including a full mock response object.
                octoHttpResult = CommandHandler.Get().HandleCommand(httpInitialContext, self.UploadBody)
            else:
                # This is a normal web request, first ensure they are allowed.
                # Note we must always allow absolute paths, since these can be services like Spoolman or OctoFarm.
                if OctoHttpRequest.GetDisableHttpRelay() and httpInitialContext.PathType() != PathTypes.Absolute:
                    self.Logger.warning("OctoWebStreamHttpHelper got a request but the http relay is disabled.")
                    self.WebStream.SetClosedDueToFailedRequestConnection()
                    self.WebStream.Close()
                    return

                # For all web requests, check our in memory read-to-go cache.
                # If available, this will return the object. On a miss it will return None
                slipstream = Compat.GetSlipstream()
                if slipstream is not None:
                    octoHttpResult = slipstream.GetCachedOctoHttpResult(httpInitialContext)

                # Check if we got a cache hit.
                if octoHttpResult is not None:
                    isFromCache = True
                else:
                    # If we don't have a valid result yet, do the normal http path.
                    octoHttpResult = OctoHttpRequest.MakeHttpCallOctoStreamHelper(self.Logger, httpInitialContext, method, sendHeaders, self.UploadBody)
        finally:
            # Ensure the upload body is always cleaned up after the request is done.
            self.UploadBody.Cleanup()


        # If None is returned, it failed.
        # Since the request failed, we want to just close the stream, since it's not a protocol failure.
        if octoHttpResult is None:
            path = OctoStreamMsgBuilder.BytesToString(httpInitialContext.Path())
            self.Logger.warning(self.getLogMsgPrefix() + " failed to make http request. octoHttpResult was None; url:"+str(path))
            self.WebStream.SetClosedDueToFailedRequestConnection()
            self.WebStream.Close()
            return

        # On success, unpack the result.
        uri = octoHttpResult.Url
        requestExecutionEnd = time.time()

        # Now that we have a valid response, use a with block to ensure no matter what it gets closed when we leave.
        # This is important since we use the stream flag, otherwise close() will not get called and the connection will remain open.
        # Note that close() could throw in bad cases, but that's ok because this function is allowed to throw on errors and the octostream will be cleaned up.
        with octoHttpResult:

            # Like nginx with proxy_cache, answer a GET/HEAD whose validators match the fresh 200 with
            # a 304, even if the origin ignored them, so the unchanged body is never read or sent.
            # See HttpHeaderPolicy.IsNotModified for the exact rules and their trade-offs. Pages that
            # OctoEverywhere may rewrite are excluded: the client's copy could predate the rewrite (for
            # example, cached while the page was no-transform), so the origin's ETag can't vouch for
            # it. The path check is evaluated last because it is the least likely to matter.
            if (not isFromCache and HttpHeaderPolicy.IsNotModified(method, sendHeaders, octoHttpResult.StatusCode, octoHttpResult.Headers)
                    and not self._MayRewriteResponseBody(uri)):
                octoHttpResult.ConvertToNotModified()

            # Bodyless methods and statuses still forward the origin's metadata headers.
            hasResponseBody = octoHttpResult.HasResponseBody(method)

            # HEAD and 304 may describe a representation's length while transferring zero bytes.
            # Other bodyless statuses must not expose a stale nonzero payload length.
            if 100 <= octoHttpResult.StatusCode < 200 or octoHttpResult.StatusCode in (204, 205):
                octoHttpResult.Headers.pop("Content-Length", None)

            # Before we check the headers, check if we are using a full body buffer.
            # If we are using a full body buffer, we need to ensure the content header is set. This will do a few things:
            #   - It will make the request more efficient since we can allocate the fully know buffer size.
            #   - It will make the send loop more efficient, since we know we are only sending one big chunk of data.
            c_contentLengthHeaderKeyLower = "content-length"
            if hasResponseBody and octoHttpResult.FullBodyBuffer is not None:
                # We set this flag so other parts of this class that need to know if we are using it or not
                # this way we only have one check that enables or disables it.
                self.IsUsingFullBodyBuffer = True

                # Figure out the size of the fully body buffer.
                # Note that if the buffer is compressed, we need to use the OG size of the buffer, which is stored in the result.
                # The FULL buffer size must be set in the content-length, not the compressed size, since the compression is just for our link, it's decompressed when the
                # message is unpacked.
                fullContentBufferSize = len(octoHttpResult.FullBodyBuffer)
                if octoHttpResult.BodyBufferCompressionType != DataCompression.DataCompression.None_:
                    fullContentBufferSize = octoHttpResult.BodyBufferPreCompressSize

                # See what the current header is (if there is one). If it's set, it should match.
                if c_contentLengthHeaderKeyLower in octoHttpResult.Headers:
                    curHeaderLen = int(octoHttpResult.Headers[c_contentLengthHeaderKeyLower])
                    if curHeaderLen != fullContentBufferSize:
                        self.Logger.error(f"Request {uri} had a content length set ({curHeaderLen}) but its different from the full body length size: {fullContentBufferSize}")

                # Ensure the header is set to the current buffer size.
                octoHttpResult.Headers[c_contentLengthHeaderKeyLower] = str(fullContentBufferSize)

            # Next, check if this response is using a custom body callback
            if octoHttpResult.GetCustomBodyStreamCallback is not None:
                # We set this flag so other parts of this class that need to know if we are using it or not
                # this way we only have one check that enables or disables it.
                self.IsUsingCustomBodyStreamCallbacks = True

            # Look at the headers to see what kind of response we are dealing with.
            # See if we find a content length, for http request that are streams, there is no content length.
            contentLength:Optional[int] = None
            # We will also look for the content type, and look for a boundary string if there is one
            # The boundary stream is used for webcam streams, and it's an ideal place to package and send each frame
            boundaryStr:Optional[str] = None
            # Pull out the content type value, so we can use it to figure out if we want to compress this data or not
            contentTypeLower:Optional[str] = None
            ogLocationHeaderValue:Optional[str] = None
            headers = octoHttpResult.Headers
            for name, value in headers.items():
                nameLower = name.lower()

                if nameLower == c_contentLengthHeaderKeyLower:
                    contentLength = int(value)

                elif nameLower == "content-type":
                    contentTypeLower = value.lower()

                    # Look for a boundary string, something like this: `multipart/x-mixed-replace;boundary=boundarydonotcross`
                    indexOfBoundaryStart = contentTypeLower.find('boundary=')
                    if indexOfBoundaryStart != -1:
                        # Move past the string we found
                        indexOfBoundaryStart += len('boundary=')
                        # We should find a boundary, use the original case to parse it out.
                        boundaryStr = value[indexOfBoundaryStart:].strip()
                        if len(boundaryStr) == 0:
                            self.Logger.error("We found a boundary stream, but didn't find the boundary string. "+ contentTypeLower)
                            continue

                elif nameLower == "location":
                    # We have noticed that some proxy servers aren't setup correctly to forward the x-forwarded-for and such headers.
                    # So when the web server responds back with a 301 or 302, the location header might not have the correct hostname, instead an ip like 127.0.0.1.
                    ogLocationHeaderValue = value
                    octoHttpResult.Headers[name] = HeaderHelper.CorrectLocationResponseHeaderIfNeeded(self.Logger, uri, value, sendHeaders)

            if ogLocationHeaderValue is not None:
                # Also set the og location, so the server has it if it needs it.
                # This has to be set out of the loop.
                octoHttpResult.Headers["x-og-location"] = ogLocationHeaderValue

            if not hasResponseBody:
                # This drives relay framing and quota accounting; keep representation metadata in headers.
                contentLength = 0

            if octoHttpResult.Headers.get("Content-Encoding", "").strip().lower() not in ("", "identity"):
                # Multipart boundaries describe decoded content. Forward encoded bodies as raw bytes;
                # attempting to parse those boundaries would corrupt/truncate the compressed stream.
                boundaryStr = None

            # We also look at the content-type to determine if we should add compression to this request or not.
            # general rule of thumb is that compression is quite cheap but really helps with text, so we should compress when we
            # can.
            compressBody = hasResponseBody and self.shouldCompressBody(contentTypeLower, octoHttpResult, contentLength)

            # If the content length is known, tell the compression system, which will help performance.
            if contentLength is not None:
                self.CompressionContext.SetTotalCompressedSizeOfData(contentLength)

            # Since streams with unknown content-lengths can run for a while, report now when we start one.
            # If the status code is 304 or 204, we don't expect content.
            if self.Logger.isEnabledFor(logging.DEBUG) and contentLength is None and octoHttpResult.StatusCode != 304 and octoHttpResult.StatusCode != 204:
                self.Logger.debug(
                    "%sSTARTING %s [upload:%ss; request_exe:%ss; ] type:%s status:%s for %s",
                    self.getLogMsgPrefix(),
                    method,
                    format(requestExecutionStart - self.OpenedTime, ".3f"),
                    format(requestExecutionEnd - requestExecutionStart, ".3f"),
                    contentTypeLower,
                    octoHttpResult.StatusCode,
                    uri,
                )

            # Check for a response handler and if we have one, check if it might want to edit the response of this call.
            # If so, it will return a context object. If not, it will return None.
            responseHandlerContext:Optional[Any] = None
            webRequestResponseHandler = Compat.GetWebRequestResponseHandler()
            if (hasResponseBody and webRequestResponseHandler is not None
                    and not HttpHeaderPolicy.HasNoTransform(sendHeaders.items())
                    and not HttpHeaderPolicy.HasNoTransform(octoHttpResult.Headers.items())):
                responseHandlerContext = webRequestResponseHandler.CheckIfResponseNeedsToBeHandled(uri)

            # Setup a loop to read the stream and push it out in multiple messages.
            contentReadBytes = 0
            nonCompressedContentReadSizeBytes = 0
            isFirstResponse = True
            isLastMessage = False
            messageCount = 0

            # Allow Close() to interrupt our body reads.
            # This must be set before the loop checks IsClosed, so no matter when we are closed, either the loop sees it or the read is interrupted.
            response = octoHttpResult.ResponseForBodyRead
            if response is not None and hasResponseBody and not self.IsUsingFullBodyBuffer and not self.IsUsingCustomBodyStreamCallbacks:
                StreamReadHelper.PrepareForInterrupt(response.raw)
                self.ResponseBeingRead = response

            # Continue as long as the stream isn't closed and we haven't sent the close message.
            # We don't check th body read sizes here, because we don't want to duplicate that logic check.
            while self.IsClosed is False and isLastMessage is False:

                # Before we process the response, make sure we shouldn't defer for a high pri request
                self.checkForDelayIfNotHighPri()

                # This is an interesting check. If we are spinning to deliver a http body, and we detect that what we are compressing
                # is larger than the OG body, we will disable compression for all future messages. We do this because any files that's already
                # compressed (video, audio, images, or files) will be the same after compression but with overhead added.
                # We take a big time hit applying the compression, which is usually offset by the size reduction, but if that's not the case, disable it.
                # If the compressed stream size (contentReadBytes) is larger than  90% of the original stream size(nonCompressedContentReadSizeBytes), stop compression.
                if compressBody and contentReadBytes != 0 and nonCompressedContentReadSizeBytes != 0 and contentReadBytes > nonCompressedContentReadSizeBytes * 0.9:
                    compressBody = False
                    self.Logger.info(f"We detected that the compression being applied to this stream was inefficient, so we are disabling compression. Compression: {float(contentReadBytes)/float(nonCompressedContentReadSizeBytes)} URL: {uri}")

                # Prepare a response.
                # In the past we started the message here, but the problem is we don't really know how large to make it.
                # So instead, we build this context and let the body read function tell us how much data it read.
                builderContext = MsgBuilderContext()

                # Unless we are skipping the body read, do it now.
                # Bodyless methods/statuses can still carry representation metadata in their headers.
                if not hasResponseBody:
                    # Use zero read defaults.
                    nonCompressedBodyReadSize = 0
                    lastBodyReadLength = 0
                    dataOffset = None
                    # Note that compressBody will be set to false in the special case below.
                else:
                    # Start by reading data from the response.
                    # This function will return a read length of 0 and a null data offset if there's nothing to read.
                    # Otherwise, it will return the length of the read data and the data offset in the buffer.
                    try:
                        nonCompressedBodyReadSize, lastBodyReadLength, dataOffset = self.readContentFromBodyAndMakeDataVector(builderContext, octoHttpResult, boundaryStr, compressBody, contentTypeLower, contentLength, responseHandlerContext)
                    except HttpBodyReadError:
                        # A control-only close signals a failed request. Sending
                        # the normal final message would bless a truncated body.
                        if not self.IsClosed:
                            self.Logger.info(f"{self.getLogMsgPrefix()}Upstream HTTP response was interrupted. cl:{contentLength}, got:{nonCompressedContentReadSizeBytes} {uri}")
                            self.WebStream.Close()
                        return
                contentReadBytes += lastBodyReadLength
                nonCompressedContentReadSizeBytes += nonCompressedBodyReadSize

                # Ensure that the build was created by now. In most cases it's created with the body read, but in other cases where there's no body, we create it now.
                if builderContext.Builder is None:
                    builderContext.CreateBuilder()

                # Special Case - If this request was handled by the Web Request Response Handler, the body buffer might have been edited.
                # We need to update the content length for the message, so it's sent correctly in the OctoStream response.
                # Since we know we read the entire file at once, this should be the first message, which means updating it now
                # works. This is a little hacky, there could be a better way to do this.
                if responseHandlerContext is not None and contentLength is not None:
                    if isFirstResponse is False:
                        self.Logger.error("We edited the response and need to update the request content length but this isn't the first request?")
                    # Always update the content length, because the new size could be smaller or larger than the original.
                    contentLength = nonCompressedBodyReadSize

                # Kind of Special Case - We also need to check if the body read got anything back.
                # We have seen some web servers that will return a 404 for a resource like a JS file, the content length will be None but the content type will be "application/javascript"
                # This means we might have set the `compressBody` flag to True, but we didn't get any data back. In this case, we need to set the compressBody flag to False.
                # Or else the logic that sends the compression type will fail, because no compression type was set.
                if compressBody and isFirstResponse and nonCompressedBodyReadSize == 0:
                    # Ensure the compression type is not set.
                    if self.CompressionType is not None:
                        raise Exception(f"We found a request that had compression enabled, but didn't read a body length, but it has a compression type set. status: {octoHttpResult.StatusCode} url: {uri}, readSize: {contentReadBytes}, fullbuffercompression: {octoHttpResult.BodyBufferCompressionType}, contentType: {contentTypeLower}, contentLength: {contentLength}")
                    compressBody = False

                # Since this operation can take a while, check if we closed.
                if self.IsClosed:
                    break

                # Validate.
                if hasResponseBody and contentLength is not None and (nonCompressedContentReadSizeBytes > contentLength
                        or (dataOffset is None and nonCompressedContentReadSizeBytes < contentLength)):
                    self.Logger.warning(f"{self.getLogMsgPrefix()}Upstream response length mismatch, closing this stream. cl:{contentLength}, got:{nonCompressedContentReadSizeBytes} {uri}")
                    self.WebStream.Close()
                    return

                # Check if this is the last message.
                # This is the last message if...
                #  - The data offset is ever None, this means we have read the entire body as far as the request system is concerned.
                #  - We have an expected length and we have hit it or gone over it.
                isLastMessage = dataOffset is None or (contentLength is not None and nonCompressedContentReadSizeBytes >= contentLength)

                # Special Case - If this request has no body, we need to make sure we the `compressBody` flag is set to false.
                # For example, if this request is not 200 but has no content, compressBody might be set but we didn't read any body, so we didn't compress anything,
                # and thus self.CompressionType will not be set.
                if isLastMessage and nonCompressedContentReadSizeBytes == 0:
                    self.Logger.debug("%s read no body so we will turned off the compressBody flag.", self.getLogMsgPrefix())
                    compressBody = False

                builder = builderContext.Builder
                if builder is None:
                    raise Exception("We are trying to send a message but the builder is None. This should never happen.")

                # If this is the first response in the stream, we need to send the initial http context and status code.
                httpInitialContextOffset:Optional[int] = None
                statusCode:Optional[int] = None
                if isFirstResponse is True:
                    # Set the status code, so it's sent.
                    statusCode = octoHttpResult.StatusCode

                    # Gather the headers, if there are any. This will return None if there are no headers to send.
                    headerVectorOffset = self.buildHeaderVector(builder, octoHttpResult)

                    # Build the initial context. We should always send a http initial context on the first response,
                    # even if there are no headers in t.
                    HttpInitialContext.Start(builder)
                    if headerVectorOffset is not None:
                        HttpInitialContext.AddHeaders(builder, headerVectorOffset)
                    httpInitialContextOffset = HttpInitialContext.End(builder)

                # Now build the return message
                WebStreamMsg.Start(builder)
                WebStreamMsg.AddStreamId(builder, self.Id)
                # Indicate this message has data, even if it's just the initial http context (because there's no data for this request)
                WebStreamMsg.AddIsControlFlagsOnly(builder, False)
                if statusCode is not None:
                    WebStreamMsg.AddStatusCode(builder, statusCode)
                if dataOffset is not None:
                    WebStreamMsg.AddData(builder, dataOffset)
                if httpInitialContextOffset is not None:
                    # This should always be not null for the first response.
                    WebStreamMsg.AddHttpInitialContext(builder, httpInitialContextOffset)
                if isFirstResponse is True and contentLength is not None:
                    # Only on the first response, if we know the full size, set it.
                    WebStreamMsg.AddFullStreamDataSize(builder, contentLength)
                if compressBody:
                    # If we are compressing, we need to add what we are using and what the original size was.
                    if self.CompressionType is None:
                        raise Exception("The body of this message should be compressed but not compression type is set.")
                    WebStreamMsg.AddDataCompression(builder, self.CompressionType)
                    WebStreamMsg.AddOriginalDataSize(builder, nonCompressedBodyReadSize)
                if isLastMessage:
                    # If this is the last message because we know the body is all
                    # sent, indicate that the data stream is done and send the close message.
                    WebStreamMsg.AddIsDataTransmissionDone(builder, True)
                    WebStreamMsg.AddIsCloseMsg(builder, True)
                if self.MultipartReadsPerSecond != 0:
                    # If this is a multipart stream (webcam streaming), every 1 second a value will be dumped into MultipartReadsPerSecond
                    # when it's there, we want to send it to the server for telemetry, and then zero it out.
                    if self.Logger.isEnabledFor(logging.DEBUG):
                        self.Logger.debug(
                            "Multipart Stats; reads per second: %s, body read high water mark %sms, socket write high water mark %sms",
                            self.MultipartReadsPerSecond,
                            format(self.BodyReadTimeHighWaterMarkSec * 1000.0, ".2f"),
                            format(self.ServiceUploadTimeHighWaterMarkSec * 1000.0, ".2f"),
                        )
                    if self.MultipartReadsPerSecond > 255 or self.MultipartReadsPerSecond < 0:
                        self.Logger.warning("self.MultipartReadsPerSecond is larger than uint8. "+str(self.MultipartReadsPerSecond))
                        self.MultipartReadsPerSecond  = 255
                    WebStreamMsg.AddMultipartReadsPerSecond(builder, self.MultipartReadsPerSecond)
                    self.MultipartReadsPerSecond = 0
                    # Also attach the other stats.
                    bodyReadTimeHighWaterMarkMs = int(self.BodyReadTimeHighWaterMarkSec * 1000.0)
                    self.BodyReadTimeHighWaterMarkSec = 0.0
                    if bodyReadTimeHighWaterMarkMs > 65535 or bodyReadTimeHighWaterMarkMs < 0:
                        bodyReadTimeHighWaterMarkMs  = 65535
                    WebStreamMsg.AddBodyReadTimeHighWaterMarkMs(builder, bodyReadTimeHighWaterMarkMs)

                    serviceUploadTimeHighWaterMarkMs = int(self.ServiceUploadTimeHighWaterMarkSec * 1000.0)
                    self.ServiceUploadTimeHighWaterMarkSec = 0.0
                    if serviceUploadTimeHighWaterMarkMs > 65535 or serviceUploadTimeHighWaterMarkMs < 0:
                        serviceUploadTimeHighWaterMarkMs  = 65535
                    WebStreamMsg.AddSocketSendTimeHighWaterMarkMs(builder, serviceUploadTimeHighWaterMarkMs)

                webStreamMsgOffset = WebStreamMsg.End(builder)

                # Wrap in the OctoStreamMsg and finalize.
                buffer, msgStartOffsetBytes, msgSizeBytes = OctoStreamMsgBuilder.CreateOctoStreamMsgAndFinalize(builder, MessageContext.MessageContext.WebStreamMsg, webStreamMsgOffset)

                # Send the message.
                # If this is the last, we need to make sure to set that we have set the closed flag.
                serviceSendStartSec = time.time()
                self.WebStream.SendToOctoStream(buffer, msgStartOffsetBytes, msgSizeBytes, isLastMessage, True)
                thisServiceSendTimeSec = time.time() - serviceSendStartSec
                self.ServiceUploadTimeSec += thisServiceSendTimeSec
                if thisServiceSendTimeSec > self.ServiceUploadTimeHighWaterMarkSec:
                    self.ServiceUploadTimeHighWaterMarkSec = thisServiceSendTimeSec

                # Do a debug check to see if our pre-allocated flatbuffer size was too small.
                # If this fires often, we should increase the c_MsgStreamOverheadSize size.
                finalFullBufferBytes = len(buffer)
                if finalFullBufferBytes > lastBodyReadLength + builderContext.c_MsgStreamOverheadSize and self.Logger.isEnabledFor(logging.DEBUG):
                    delta = msgSizeBytes - (lastBodyReadLength + builderContext.c_MsgStreamOverheadSize)
                    self.Logger.warning(f"The flatbuffer internal buffer had to be resized from the guess we set. Flatbuffer full buffer size: {finalFullBufferBytes}, last body read length: {lastBodyReadLength}; overage delta: {delta}")

                # Clear this flag
                isFirstResponse = False
                messageCount += 1

            # Log about it - only if debug is enabled. Otherwise, we don't want to waste time making the log string.
            responseWriteDone = time.time()
            if self.Logger.isEnabledFor(logging.DEBUG):
                self.Logger.debug(
                    "%s%s [upload:%ss; request_exe:%ss; send:%ss; body_read:%ss; compress:%ss; octo_stream_upload:%ss] size:(%s->%s) compressed:%s msgcount:%s accumulatedStreamReader:%s type:%s status:%s cached:%s for %s",
                    self.getLogMsgPrefix(),
                    method,
                    format(requestExecutionStart - self.OpenedTime, ".3f"),
                    format(requestExecutionEnd - requestExecutionStart, ".3f"),
                    format(responseWriteDone - requestExecutionEnd, ".3f"),
                    format(self.BodyReadTimeSec, ".3f"),
                    format(self.CompressionTimeSec, ".3f"),
                    format(self.ServiceUploadTimeSec, ".3f"),
                    nonCompressedContentReadSizeBytes,
                    contentReadBytes,
                    compressBody,
                    messageCount,
                    self.HttpStreamAccumulationReader is not None,
                    contentTypeLower,
                    octoHttpResult.StatusCode,
                    isFromCache,
                    uri,
                )


    def buildHeaderVector(self, builder:octoflatbuffers.Builder, httpResult:HttpResult) -> Optional[int]:
        # Gather up the headers to return.
        headerTableOffsets:List[int] = []
        headers = httpResult.Headers
        excludedHeaders = HttpHeaderPolicy.GetHopByHopHeaderNames(headers.items())
        for name, value in headers.items():
            nameLower = name.lower()

            # Preserve representation metadata, including Content-Encoding: the raw body is
            # unchanged by relay transport compression. Each HTTP leg owns its hop-specific fields.
            if nameLower in excludedHeaders:
                continue
            if not HttpHeaderPolicy.IsValidHeader(name, value):
                self.Logger.warning("buildHeaderVector ignored an invalid HTTP header.")
                continue
            # Allocate strings
            keyOffset = builder.CreateString(name) #pyright: ignore[reportUnknownMemberType]
            valueOffset = builder.CreateString(value) #pyright: ignore[reportUnknownMemberType]
            # Create the header table
            HttpHeader.Start(builder)
            HttpHeader.AddKey(builder, keyOffset)
            HttpHeader.AddValue(builder, valueOffset)
            headerTableOffsets.append(HttpHeader.End(builder)) #pyright: ignore[reportUnknownMemberType]

        # Check if there were any headers, if not, return null so we don't set the vector.
        if len(headerTableOffsets) == 0:
            return None

        # Build the heaver vector
        HttpInitialContext.StartHeadersVector(builder, len(headerTableOffsets)) #pyright: ignore[reportUnknownMemberType]
        for offset in reversed(headerTableOffsets):
            # This function was very hard to find, I eventually found an example in the
            # py samples in the flatbuffer repo.
            builder.PrependUOffsetTRelative(offset) #pyright: ignore[reportUnknownMemberType]
        return builder.EndVector() #pyright: ignore[reportUnknownMemberType]


    def getLogMsgPrefix(self) -> str:
        return "Web Stream http ["+str(self.Id)+"] "


    # True when the platform's response handler may rewrite this URL's body (Moonraker responses).
    # This is a path match only, so it is cheap and independent of the current response's headers.
    def _MayRewriteResponseBody(self, uri:str) -> bool:
        webRequestResponseHandler = Compat.GetWebRequestResponseHandler()
        return webRequestResponseHandler is not None and webRequestResponseHandler.CheckIfResponseNeedsToBeHandled(uri) is not None


    # Based on the content-type header, this determines if we would apply compression or not.
    # Returns true or false
    def shouldCompressBody(self, contentTypeLower:Optional[str], httpResult:HttpResult, contentLengthOpt:Optional[int]) -> bool:
        # Compression isn't too expensive in terms of cpu cost but for text, it drastically
        # cuts the size down (ike a 75% reduction.) So we are quite liberal with our compression.

        # If there is a full body buffer and and it's already compressed, always return true.
        # This ensures the message is flagged correctly for compression and the body reading system
        # will also read the flag and skip the compression.
        if httpResult.BodyBufferCompressionType != DataCompression.DataCompression.None_:
            return True

        # Some origins ignore Accept-Encoding: identity. Preserve their encoded bytes and avoid
        # spending CPU compressing them again. The check above must still flag precompressed tunnel buffers.
        if httpResult.Headers.get("Content-Encoding", "").strip().lower() not in ("", "identity"):
            return False

        # Make sure we have a known length and it's not too small to compress.
        if contentLengthOpt is not None and contentLengthOpt < Compression.MinSizeToCompress:
            return False

        # If we don't know what this is, we don't want to compress it.
        # Compressing the body of a compressed thing will make it larger and takes a good amount of time,
        # so we don't want to waste time on it.
        if contentTypeLower is None:
            return False

        # We will compress...
        #   - Any thing that has text/ in it
        #   - Anything that says it's javascript
        #   - Anything that says it's json
        #   - Anything that's xml
        #   - Anything that's svg
        #   - Anything that's a application/octet-stream - moonraker sends unknown file types as these.
        #   - The rest of Cloudflare's compressible types, like fonts, icons, protobuf, and wasm.
        # A wrong guess costs little: the read loop stops compressing a stream that doesn't shrink.
        return (contentTypeLower.find("text/") != -1 or contentTypeLower.find("javascript") != -1
                or contentTypeLower.find("json") != -1 or contentTypeLower.find("xml") != -1
                or contentTypeLower.find("svg") != -1 or contentTypeLower.find("application/octet-stream") != -1
                or contentTypeLower.split(";", 1)[0].strip() in HttpHeaderPolicy.c_TunnelCompressibleTypes)


    # Reads data from the response body, puts it in a data vector, and returns the offset.
    # If the body has been fully read, this should return ogLen == 0, len = 0, and offset == None
    # The read style depends on the presence of the boundary string existing.
    def readContentFromBodyAndMakeDataVector(
                self,
                builderContext:MsgBuilderContext,
                httpResult:HttpResult,
                boundaryStr:Optional[str],
                shouldCompress:bool,
                contentTypeLower:Optional[str],
                contentLength:Optional[int],
                responseHandlerContext:Optional[Any]
            ) -> Tuple[int, int, Optional[int]]:
        # This is the max size each body read will be.
        defaultBodyReadSizeBytes = MemoryManager.OctoWebStreamHttpHelper_DefaultBodyReadSizeBytes

        # If we are going to compress this read, use a higher number. Since most of what we compress is text,
        # and that text usually compresses down to 25% of the og size, we use a x2 multiplier as a balance
        # between throughput and memory pressure on low-end devices like Raspberry Pi.
        if shouldCompress:
            defaultBodyReadSizeBytes = defaultBodyReadSizeBytes * 2

        # Finally check if we know the content length of the request. If we do, we will set the buffer to be exactly that value.
        # This is a lot more efficient, because we only allocate a buffer the exact size we need for the request.
        # But we want to limit the max size of the buffer, so we don't allocate a huge buffer for a large request.
        if contentLength is not None:
            defaultBodyReadSizeBytes = min(defaultBodyReadSizeBytes, contentLength)

        # Some requests like snapshot requests will already have a fully read body. In this case we use the existing body buffer instead of reading from the body.
        # Important! If the NeedsRelease flag is set we must release the buffer after we are done so the underlying buffer can be used on the next pass.
        # BUT not all buffers are owned by us, for example quick cam buffers, so we can't release everything.
        finalDataBufferNeedsReleased = False
        finalDataBuffer:BufferOrNone = None
        finalDataBufferCreationSize:Optional[int] = None
        try:
            bodyReadStartSec = time.time()
            if self.IsUsingFullBodyBuffer:
                # In this case, the entire buffer and size are known, so we get them all in one go.
                finalDataBuffer = httpResult.FullBodyBuffer
            elif self.IsUsingCustomBodyStreamCallbacks:
                # In this case we just call this callback, and send whatever it sends. Note that even if this is a boundary stream, we just send back what it sends.
                # If None is returned, we are done.
                callback = httpResult.GetCustomBodyStreamCallback
                if callback is None:
                    raise Exception("The custom body stream callback returned None, but we are trying to read the body.")
                finalDataBuffer = callback()
            else:
                # If the boundary string exist and is not empty, we will use it to try to read the data.
                # Unless the self.ChunkedBodyHasNoContentLengthHeaders flag has been set, which indicate we have read the body has chunks
                # and failed to find any content length headers. In that case, we will just read fixed sized chunks.
                if self.ChunkedBodyHasNoContentLengthHeaders is False and boundaryStr is not None and len(boundaryStr) != 0:
                    # Try to read a single boundary chunk
                    # This reads into the temp body buffer, so we need to set finalDataBufferCreationSize to slice it.
                    finalDataBufferCreationSize = self.readStreamChunk(httpResult, boundaryStr)
                else:
                    if self.HttpStreamAccumulationReader is not None or (responseHandlerContext is None and self.shouldDoUnknownBodyChunkRead(contentTypeLower, contentLength)):
                        # According to the HTTP 1.1 spec, if there's no content length and no boundary string, then the body is chunk based transfer encoding.
                        # Note that once we do on read as an unknown body size chunk read, we need to always do it, since there's a thread reading the body.
                        if self.HttpStreamAccumulationReader is None:
                            # Even though we read complete chunks as they come in, we might want to buffer smaller chunks up before sending them so the compression and stream is more efficient.
                            # This does need to be small, because we want reading this min time period back to back, we are reading a chunk, doing all of the send logic, and then spinning back to here.
                            # So if we set this at exactly 16.6 for a 60fps stream, for example, we will fall behind.
                            # So we set the accumulation time to 10ms, which should be small enough to not cause issues.
                            self.HttpStreamAccumulationReader = HttpStreamAccumulationReader(
                                self.Logger,
                                self.Id,
                                httpResult,
                                accumulationTimeSec=0.010,
                            )
                            # Close may race with the constructor before the reader
                            # is published to the shared websocket thread.
                            if self.IsClosed:
                                self.HttpStreamAccumulationReader.CloseAsync()
                                return (0, 0, None)
                        finalDataBuffer = self.HttpStreamAccumulationReader.Read()
                        if finalDataBuffer is None and self.HttpStreamAccumulationReader.ReadFailed:
                            raise HttpBodyReadError()
                    else:
                        # If there is no boundary string, but we know the content length, it's safe to just read.
                        # This will block until either the full defaultBodyReadSizeBytes is read or the full request has been received.
                        # If this returns None, we hit a read timeout or the stream is done, so we are done.

                        if responseHandlerContext:
                            # If this request will be handled by the a response handler, we need to load the full body into one buffer.
                            # We have to be careful with the size, because on some platforms (like the K1) whatever size we pass it will try to allocate
                            # into one buffer. If we know the context length, us it. Otherwise, set something that's reasonably large.
                            if contentLength is not None:
                                # We know the server will not accept a message larger than this, so we need to blow up now.
                                if contentLength > MemoryManager.Global_MaxSingleChunkSizeBytes:
                                    self.Logger.error(f"The content length of this request is larger than the max single chunk size. cl:{contentLength}, max:{MemoryManager.Global_MaxSingleChunkSizeBytes}. This might cause issues since we have to read it all into one buffer for the response handler. We will set the read buffer to the max single chunk size, but this might cause out of memory issues on low end devices.")
                                    raise Exception("The content length of this request is larger than the max single chunk size, which is not supported for requests that use the response handler. cl:"+str(contentLength)+", max:"+str(MemoryManager.Global_MaxSingleChunkSizeBytes))
                                defaultBodyReadSizeBytes = min(contentLength, MemoryManager.Global_MaxSingleChunkSizeBytes)
                            else:
                                defaultBodyReadSizeBytes = MemoryManager.Global_MaxSingleChunkSizeBytes

                        # Use the temp body buffer to read into, this is reused across reads to avoid multiple allocations.
                        # This reads into the temp body buffer, so we need to set finalDataBufferCreationSize to slice it.
                        tempBodyBuffer = self._EnsureBodyReadTempBufferSize(defaultBodyReadSizeBytes).ForceAsByteArray()
                        finalDataBufferCreationSize = self.doBodyReadInto(httpResult, tempBodyBuffer, 0, defaultBodyReadSizeBytes)

            # If this is set, we read data into the temp buffer and we need to create the final data buffer from it.
            if finalDataBufferCreationSize is not None and finalDataBufferCreationSize > 0:
                # The temp buffer must have a valid value if we are here.
                if self.BodyReadTempBuffer is None:
                    raise Exception("The body read temp buffer is None, but we are trying to read the body.")
                # We create a memory view from the buffer, which is a zero copy operation and zero copy slicing.
                # This allows us to pass the buffer around without copying it, but we do have to be sure to release the memory views when we are done.
                # This first memoryview is created and destroyed here using the with block.
                with memoryview(self.BodyReadTempBuffer.Get()) as mv:
                    # NOTE this slice ALSO CREATES A MEMORY VIEW, which is then owned by the buffer, so it needs to be released.
                    mvSlice = mv[0:finalDataBufferCreationSize]
                    finalDataBuffer = Buffer(mvSlice)
                    finalDataBufferNeedsReleased = True

            # Keep track of read times.
            thisBodyReadTimeSec = time.time() - bodyReadStartSec
            self.BodyReadTimeSec += thisBodyReadTimeSec
            if thisBodyReadTimeSec > self.BodyReadTimeHighWaterMarkSec:
                self.BodyReadTimeHighWaterMarkSec = thisBodyReadTimeSec

            # If the final data buffer has been set to None, it means the body is not empty
            if finalDataBuffer is None:
                # A handler normally rewrites Content-Length after a complete
                # read. Never replace an expected nonempty body with a zero.
                if responseHandlerContext is not None and contentLength:
                    raise HttpBodyReadError()
                return (0, 0, None)

            # Before we do any compression, check if there is a response handler context, meaning there's a response handler that
            # might want to edit the body buffer before it's compressed.
            if responseHandlerContext:
                if contentLength is not None and len(finalDataBuffer) != contentLength:
                    raise HttpBodyReadError()
                else:
                    # If we have the compat handler, give it the buffer before we finalize the size, as it might want to edit the buffer.
                    webResponseHandler = Compat.GetWebRequestResponseHandler()
                    if webResponseHandler is not None:
                        finalDataBuffer = webResponseHandler.HandleResponse(responseHandlerContext, httpResult, finalDataBuffer) #pyright: ignore[reportArgumentType]
                    # Important! If the response handler has edited the buffer, we need to update the content length to match the new size.
                    # This is safe to do because currently we always read the entire buffer for a responseHandlerContext into one buffer, thus there's only one read, and this is the read.
                    # The function that calls readContentFromBodyAndMakeDataVector will correct the content header length in the main class, but we must update the encryption context
                    # otherwise the zstandard lib encryption will fail.
                    self.CompressionContext.SetTotalCompressedSizeOfData(len(finalDataBuffer))

            # If we were asked to compress, do it
            originalBufferSize = len(finalDataBuffer)

            # Check to see if this was a full body buffer, if it was already compressed.
            if httpResult.BodyBufferCompressionType != DataCompression.DataCompression.None_:
                # The full body buffer was already compressed and set, so update the other compression values.
                originalBufferSize = httpResult.BodyBufferPreCompressSize
                if self.CompressionType is not None:
                    raise Exception(f"The BodyBufferCompressionType tried to be set but the compression was already set! It is {self.CompressionType} and now tried to be {httpResult.BodyBufferCompressionType}")
                self.CompressionType = httpResult.BodyBufferCompressionType

            # Otherwise, check if we should compress
            elif shouldCompress:
                compressionResult = Compression.Get().Compress(self.CompressionContext, finalDataBuffer)
                finalDataBuffer = compressionResult.Bytes
                # Init and update the total compression time if needed.
                if self.CompressionTimeSec < 0:
                    self.CompressionTimeSec = 0
                self.CompressionTimeSec += compressionResult.CompressionTimeSec
                # Set the compression type, this should only be set once and can't change.
                if self.CompressionType is None:
                    self.CompressionType = compressionResult.CompressionType
                elif self.CompressionType != compressionResult.CompressionType:
                    raise Exception(f"The data compression has changed mid stream! It was {self.CompressionType} and now tried to be {compressionResult.CompressionType}")

            # We have a data buffer and we know how large it will be.
            # Since this buffer is the majority of the flatbuffer message, we use it to create the initial size of the flatbuffer.
            # This is important, because if the buffer is too small, it will double the size in a loop until it's big enough, which is silly.
            # So ideally we use the size of the body buffer we will actually send, and add enough overhead to contain the rest of the msg data.
            finalDataBufferSizeBytes = len(finalDataBuffer)
            builderContext.CreateBuilder(finalDataBufferSizeBytes)

            # Warn if the total buffer size is too big. Add the 1kb for headers and other flatbuffer overhead.
            if finalDataBufferSizeBytes > MemoryManager.Global_MaxSingleChunkSizeBytes - 1024:
                self.Logger.warning(self.getLogMsgPrefix() + " is creating a flatbuffer message with a very large data buffer size of "+str(finalDataBufferSizeBytes)+" bytes. This is larger than the recommended max single chunk size of "+str(MemoryManager.Global_MaxSingleChunkSizeBytes)+" bytes. This will cause a disconnect.")

            builder = builderContext.Builder
            if builder is None:
                raise Exception("The builder is None, but we are trying to create a flatbuffer message.")
            return (originalBufferSize, len(finalDataBuffer), builder.CreateByteVector(finalDataBuffer)) #pyright: ignore[reportArgumentType, reportUnknownMemberType]
        finally:
            # If we own the final data buffer, we must call release.
            # This is because sometimes it's a memory view, and the view needs to be released before
            # The underlying buffer is used in the next data read.
            # BUT some buffers (like those from Quick Cam or Slipstream) are shared and we CANT release them or they will break
            # other threaded clients using them.
            if finalDataBufferNeedsReleased and finalDataBuffer is not None:
                finalDataBuffer.Release()


    # Reads a single chunk from the http response.
    # This function uses the BodyReadTempBuffer to store the data.
    # Returns the read size, 0 if the body read is complete.
    def readStreamChunk(self, httpResult:HttpResult, boundaryStr:str) -> int:
        frameSize = 0
        headerSize = 0
        foundContentLength = False
        # Read the separator with each frame for forwarding, but a camera may close
        # immediately after its last payload. Only the declared payload is required.
        c_optionalTrailerSize = len(b"\r\n")

        # If a previous call returned in the middle of a large multipart frame, continue reading only a bounded slice of that same frame.
        if self.MultipartFrameBytesRemaining > 0:
            # Compute how much to read.
            readSize = min(self.MultipartFrameBytesRemaining, MemoryManager.OctoWebStreamHttpHelper_MaxMultipartReadSizeBytes)
            tempBufferByteArray = self._EnsureBodyReadTempBufferSize(readSize).ForceAsByteArray()

            # Read however much we can.
            dataReadSize = self.doBodyReadInto(httpResult, tempBufferByteArray, 0, readSize)
            if dataReadSize <= 0:
                if self.MultipartFrameBytesRemaining > c_optionalTrailerSize:
                    raise HttpBodyReadError()
                self.MultipartFrameBytesRemaining = 0
                self._OnMultipartFrameReadComplete()
                return 0

            # Handle the result.
            self.MultipartFrameBytesRemaining -= dataReadSize
            if self.MultipartFrameBytesRemaining <= 0:
                self.MultipartFrameBytesRemaining = 0
                self._OnMultipartFrameReadComplete()
            return dataReadSize

        # If the temp array isn't setup, do it now.
        tempBufferByteArray = self._EnsureBodyReadTempBufferSize(10*1024).ForceAsByteArray()

        # Note. OctoPrint webcam streams have content-length headers in each chunk. However, the standard
        # says it's not required. So if we can find them use them, but if not we will set the
        # ChunkedBodyHasNoContentLengthHeaders so that future body reads don't attempt to find the headers again.

        # First, we need to see if we can find the content length header.
        # We will keep grabbing more and more data in loop until we find the header
        # If we can't find it after our max size, we declare it's not there (which is fine)
        # and will use a different read method going forward.
        c_maxHeaderSearchSizeBytes = 5 * 1024
        endOfAllHeadersMatch = b"\r\n\r\n"
        endOfHeaderMatch = b"\r\n"
        contentLengthHeaderName = b"content-length"
        boundaryBytes = boundaryStr.encode("utf-8")
        boundaryWithPrefixBytes = b"--" + boundaryBytes
        boundaryWithLeadingNewlineBytes = b"\r\n--" + boundaryBytes
        tempBufferFilledSize = 0
        try:
            # Loop until found or we have hit the search limit.
            while foundContentLength is False and tempBufferFilledSize < c_maxHeaderSearchSizeBytes:
                # Read a chunk to try to read the header
                # We want to read enough that we get all of the headers in one call, but not so much that
                # we accidentally read two boundary messages at once.
                # Most boundary headers fit well under 512 bytes, so reading this much
                # almost always gets all headers in a single syscall.
                readChunkSize = 512
                tempBufferByteArray = self._EnsureBodyReadTempBufferSize(tempBufferFilledSize + readChunkSize).ForceAsByteArray()
                headerBufferReadSize = self.doBodyReadInto(httpResult, tempBufferByteArray, tempBufferFilledSize, readChunkSize)

                # If this returns 0, the body read is complete
                if headerBufferReadSize == 0:
                    # We should return the length of the buffer we have read so far.
                    return tempBufferFilledSize

                tempBufferFilledSize += headerBufferReadSize

                # Validate the headers starts with what we expect.
                # According the the RFC, the boundary should start with the boundary string or '--' + boundary string.
                # However, we have also seen \r\n--<str> and also no boundary string for the first frame as well. So this might fire once or twice, and that's fine.
                # These are in order of how common they are, for perf.
                if (
                    tempBufferByteArray.startswith(boundaryWithPrefixBytes, 0, tempBufferFilledSize) is False
                    and tempBufferByteArray.startswith(boundaryBytes, 0, tempBufferFilledSize) is False
                    and tempBufferByteArray.startswith(boundaryWithLeadingNewlineBytes, 0, tempBufferFilledSize) is False
                ):
                    # Always report the first time we find this, otherwise, report only occasionally.
                    if self.MissingBoundaryWarningCounter % 120 == 0:
                        # Trim the string to print it.
                        outputStr = tempBufferByteArray[:min(tempBufferFilledSize, 40)].decode(errors="ignore")
                        self.Logger.warning("We read a web stream body frame, but it didn't start with the expected boundary header. expected:'"+boundaryStr+"' got:^^"+outputStr+"^^")
                    self.MissingBoundaryWarningCounter += 1

                # Try to find headers
                # This logic checks for errors, and if found, don't stop the logic because of them
                # This will cause us to loop again and read more. The reason for this is since we read random
                # chunks, we could read a chunk that splits the content-length header in half, which would cause errors.
                # So we just allow the system to keep reading until we hit the limit, because the next read would then have the full
                # header we are looking for.
                headerSize = tempBufferByteArray.find(endOfAllHeadersMatch, 0, tempBufferFilledSize)
                if headerSize != -1:
                    # We found at least some headers!

                    # Add 4 bytes for the \r\n\r\n end of header sequence. Also add two bytes for the \r\n at the end of this boundary chunk.
                    headerEnd = headerSize
                    headerSize += len(endOfAllHeadersMatch) + c_optionalTrailerSize

                    # Split out the headers
                    headers = tempBufferByteArray[:headerEnd].split(endOfHeaderMatch)
                    for header in headers:
                        name, _, value = header.partition(b":")
                        if name.strip().lower() == contentLengthHeaderName:
                            # We found the content-length header!
                            value = value.strip()
                            if len(value) > 0:
                                boundaryStart = value.find(b"--")
                                if boundaryStart != -1:
                                    value = value[:boundaryStart].strip()
                            if len(value) > 0:
                                frameSize = int(value)
                                foundContentLength = True
                            break

        except HttpBodyReadError:
            # The stream broke before it ended. This must not be returned as a normal end, or the client will think it got the full body.
            raise
        except Exception as e:
            Sentry.OnException(self.getLogMsgPrefix()+ " exception thrown in http stream chunk reader", e)
            return 0

        # Check if we found a content length header
        if foundContentLength is False:
            # It ok if we didn't find it, since it's not required for boundary chunks
            # In this case, we will set the flag so future reads don't try again.
            self.ChunkedBodyHasNoContentLengthHeaders = True
            # And return the length of whatever we read
            return tempBufferFilledSize

        # We have a content-length!
        # Compute how much more we need to read.
        totalFrameSize = frameSize + headerSize
        toRead = totalFrameSize - tempBufferFilledSize
        if toRead < 0:
            # Oops. This means we read into the next chunk.
            # TODO - we could update this logic to correct itself by appending this chunk data on the next chunk, but as it stands it won't work.
            # So just put the stream into the no content-length mode and return what we read.
            self.Logger.error(self.getLogMsgPrefix()+ " http stream to read size is less than 0. FrameSize:"+str(frameSize) + " HeaderSize:"+str(headerSize) + " Read:"+str(tempBufferFilledSize))
            self.ChunkedBodyHasNoContentLengthHeaders = True
            return tempBufferFilledSize

        # Read the reset of the frame up to the limit of OctoWebStreamHttpHelper_MaxMultipartReadSizeBytes
        if toRead > 0:
            remainingRoomThisRead = max(0, MemoryManager.OctoWebStreamHttpHelper_MaxMultipartReadSizeBytes - tempBufferFilledSize)
            dataReadTargetSize = min(toRead, remainingRoomThisRead)
            if dataReadTargetSize > 0:
                tempBufferByteArray = self._EnsureBodyReadTempBufferSize(tempBufferFilledSize + dataReadTargetSize).ForceAsByteArray()
                dataReadSize = self.doBodyReadInto(httpResult, tempBufferByteArray, tempBufferFilledSize, dataReadTargetSize)

                # A close-delimited response can end without a transport error, even
                # when the very first read after the frame headers returns EOF.
                if dataReadSize == 0:
                    if toRead > c_optionalTrailerSize:
                        raise HttpBodyReadError()
                    self._OnMultipartFrameReadComplete()
                    return tempBufferFilledSize

                tempBufferFilledSize += dataReadSize
                toRead -= dataReadSize

            self.MultipartFrameBytesRemaining = max(0, toRead)

            # If we still have bytes remaining, return what we have read so far, and we will read the rest on the next call.
            if self.MultipartFrameBytesRemaining > 0:
                return tempBufferFilledSize

        # If we didn't have more bytes to read, we read the entire frame into the temp buffer, so we can do the multipart frame read complete logic.
        self._OnMultipartFrameReadComplete()

        # Finally, return how much we put into the temp buffer!
        return tempBufferFilledSize


    def _OnMultipartFrameReadComplete(self) -> None:
        # Update our read rate. This is a metric we send along in the stream if the it's a multipart stream, to know how fast we are reading it.
        # Basically for webcams streamed via http, it's the frame rate.
        nowSec = time.time()
        if self.MultipartReadTimestampSec == 0:
            # This is the first read of the stream, so setup the timer.
            self.MultipartReadTimestampSec = nowSec + 1.0

        # Check if we have gone into the next time slice.
        isFirstIncrement = True
        while self.MultipartReadTimestampSec < nowSec:
            # Increment by a fixed amount, to keep the FPS steady.
            self.MultipartReadTimestampSec += 1.0
            # Dump the counter value into the main stored value. This will be picked up by the message creation process and sent to the server.
            # Note if this spins multiple times, it will be zeroed out. That would mean there's a more than 1s gap in reading.
            if isFirstIncrement is False and self.MultipartReadsPerSecond == 0:
                self.Logger.warning("Multipart read per second stats hit a period where 0 reads happened for more than second.")
            self.MultipartReadsPerSecond = self.MultipartReadsPerSecondCounter
            self.MultipartReadsPerSecondCounter = 0
            isFirstIncrement = False

        # Now increment our counter, to account for the frame we just processed.
        self.MultipartReadsPerSecondCounter += 1


    # Ensures the temp body buffer is sized correctly and returns it.
    def _EnsureBodyReadTempBufferSize(self, requiredSize:int) -> Buffer:
        if self.BodyReadTempBuffer is None:
            # If there is no buffer, make it now either using the required size or a default size, whichever is larger.
            self.BodyReadTempBuffer = Buffer(bytearray(max(10*1024, requiredSize)))
            return self.BodyReadTempBuffer
        tempBufferByteArray = self.BodyReadTempBuffer.ForceAsByteArray()
        currentSize = len(tempBufferByteArray)
        if currentSize < requiredSize:
            tempBufferByteArray.extend(bytearray(requiredSize - currentSize))
        return self.BodyReadTempBuffer


    # The most effective way to read the body is to use the readinto function, which reads directly into a pre-allocated buffer, avoiding extra allocations and copies.
    def doBodyReadInto(self, httpResult:HttpResult, targetBuffer:bytearray, offset:int, readSize:int) -> int:
        try:
            # Ensure there's an actual requests lib Response object to read from
            response = httpResult.ResponseForBodyRead
            if response is None:
                raise Exception("doBodyReadInto was called with a result that has not Response object to read from.")

            bytesRead, self.BodyReadUseReadInto = StreamReadHelper.ReadIntoByteArray(response.raw, targetBuffer, offset, readSize, self.BodyReadUseReadInto)
            if self.IsClosed:
                # Close() interrupts this read by shutting down the socket. Nothing will be sent anymore, and whatever we just read
                # might not even be valid. For https, reads after the shutdown return the raw encrypted bytes.
                return 0
            if bytesRead > 0:
                return bytesRead

            # Preserve the response.content fallback used by doBodyRead for non-streamed bodies.
            content = response.content
            contentLength = len(content)
            if contentLength > 0:
                if self.BodyReadContentFallbackOffset >= contentLength:
                    return 0
                if self.BodyReadContentFallbackOffset == 0 and contentLength > readSize:
                    self.Logger.warning("Http request has non-streamed content but it's larger than the requested readSize. Returning it in chunks.")
                bytesRead = min(contentLength - self.BodyReadContentFallbackOffset, readSize)
                readStartOffset = self.BodyReadContentFallbackOffset
                readEndOffset = readStartOffset + bytesRead
                targetBuffer[offset:offset + bytesRead] = content[readStartOffset:readEndOffset]
                self.BodyReadContentFallbackOffset = readEndOffset
                return bytesRead
            return 0

        except requests.exceptions.StreamConsumedError:
            # A fully consumed non-streamed response has reached normal EOF.
            return 0
        except (requests.exceptions.ChunkedEncodingError, urllib3.exceptions.HTTPError, OSError) as e:
            raise HttpBodyReadError() from e
        except Exception as e:
            if not self.IsClosed:
                Sentry.OnException(self.getLogMsgPrefix()+ " exception thrown in doBodyReadInto. Ending body read.", e)
            raise HttpBodyReadError() from e


    # Based on the content length and the content type, determine if we should do a doUnknownBodySizeRead read.
    # Read doUnknownBodySizeRead about why we need to use it, but since it's not efficient, we only want to use it when we know we should.
    def shouldDoUnknownBodyChunkRead(self, contentTypeLower:Optional[str], contentLengthLower:Optional[int]) -> bool:

        # If this is set, we are already doing a unknown body chunk read, so we must keep doing it.
        if self.HttpStreamAccumulationReader is not None:
            return True

        # If there's a known content length, there's no need to do this, because the normal read will fill the requested buffer size
        # but return the remainder subset immediately when the full buffer is read.
        if contentLengthLower is not None:
            return False

        # If we didn't get a content type, default to true since we don't know what this is.
        if contentTypeLower is None:
            return True

        # If we know that the content doesn't have to be streaming, it's better to use the non-unknown content size read, because it needs another thread that adds overhead.
        # So if the content type is something we know won't stream, we don't need to do it.
        # But we have to be careful, because even things like text/plane is used to do streaming logs in HA.
        if contentTypeLower.startswith("text/"):
            # For text, we only allow plain and server-sent events to take the possibly streamable path.
            if contentTypeLower.find("plain") != -1 or contentTypeLower.find("event-stream") != -1:
                return True
            # All other text don't stream.
            return False

        if contentTypeLower.startswith("image/"):
            # For images, only allow gifs to be possibly streamable
            if contentTypeLower.find("gif") != -1:
                return True
            return False

        if contentTypeLower.startswith("application/"):
            # For application, we allow octet-stream.
            if contentTypeLower.find("octet-stream") != -1:
                return True
            return False

        if contentTypeLower.startswith("font/"):
            # Never allow fonts to be streamable.
            return False

        # Otherwise, default to true
        return True


    # To speed up page load, we will defer lower pri requests while higher priority requests
    # are executing.
    def checkForDelayIfNotHighPri(self) -> None:
        # This isn't used at all right now.
        pass
        # Allow anything above Normal priority to always execute
        # if self.WebStreamOpenMsg.MsgPriority() < MessagePriority.MessagePriority.Normal:
        #     return
        # # Otherwise, we want to block for a bit if there's a high pri stream processing.
        # self.WebStream.BlockIfHighPriStreamActive()

    # Formatting helper.
    def _FormatFloat(self, value:float) -> str:
        return str(format(value, '.3f'))
