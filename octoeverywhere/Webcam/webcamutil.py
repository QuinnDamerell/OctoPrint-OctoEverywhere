import logging
from typing import Optional

from ..sentry import Sentry
from ..httpresult import HttpResult
from ..httpsessions import HttpSessions
from ..octohttprequest import OctoHttpRequest
from ..buffer import Buffer
from ..streamreadhelper import StreamReadHelper


# A simple class to hold the result of a GetSnapshotFromStream call.
class GetSnapshotFromStreamResult:
    def __init__(self, imageBuffer:Buffer, contentType:str):
        self.ImageBuffer = imageBuffer
        self.ContentType = contentType


# A result that includes what kind of jpeg header fix was needed, so callers that
# repeatedly process frames from the same camera can skip the full header scan.
class EnsureJpegHeaderInfoResult:
    def __init__(self, imageBuffer:Buffer, fixMode:int, app0IdentifierStart:int = 0):
        self.ImageBuffer = imageBuffer
        self.FixMode = fixMode
        self.App0IdentifierStart = app0IdentifierStart


# A class of common utilities for the webcam service.
class WebcamUtil:

    c_JpegHeaderFixModeUnknown = 0
    c_JpegHeaderFixModeNone = 1
    c_JpegHeaderFixModeSetApp0Identifier = 2
    c_JpegHeaderFixModeInsertApp0 = 3
    c_MaxSnapshotFrameSizeBytes = 8 * 1024 * 1024

    c_JfifApp0Header = bytes([
        0xFF, 0xE0, 0x00, 0x10,
        0x4A, 0x46, 0x49, 0x46, 0x00,
        0x01, 0x01, 0x00,
        0x00, 0x01, 0x00, 0x01,
        0x00, 0x00,
    ])

    @staticmethod
    def OpenCameraEndpoint(url:str, timeoutSec:float) -> HttpResult:
        # A derived URL belongs to the same camera. The regular HTTP relay can redirect /api
        # to Moonraker or retry a missing endpoint on other ports, including the companion itself.
        if url.startswith("/"):
            host = OctoHttpRequest.GetLocalhostAddress()
            if ":" in host and not host.startswith("["):
                host = "[" + host + "]"
            scheme = "https" if OctoHttpRequest.GetLocalHttpProxyIsHttps() else "http"
            url = f"{scheme}://{host}:{OctoHttpRequest.GetLocalHttpProxyPort()}{url}"

        # Use the relay's connection pool and local self-signed certificate policy.
        response = HttpSessions.GetSession(url).request("GET", url, headers={"Accept-Encoding": "identity"},
            timeout=timeoutSec, allow_redirects=False, stream=True, verify=False)
        try:
            return HttpResult.BuildFromRequestLibResponse(response, url)
        except Exception:
            response.close()
            raise


    # Sanity check untrusted candidate responses without decoding an image on the printer.
    @staticmethod
    def HasJpegMarkers(image:Buffer) -> bool:
        # Cameras can pad the last block after EOI. Search only the tail, without
        # copying or scanning a full-resolution frame.
        data = image.GetBytesLike()
        return data.startswith(b"\xff\xd8\xff") and data.rfind(b"\xff\xd9", -1024) >= 3


    # This will try to read a single jpeg image from a jmpeg stream.
    # The OctoHttpResult should be checked for success before calling this function.
    # Note this WILL NOT close the response object, it's up to the caller to do that.
    # Returns None on failure.
    @staticmethod
    def GetSnapshotFromStream(logger:logging.Logger, result:HttpResult, validateMultiStreamHeader:bool = True, expectedBoundary:Optional[bytes]=None) -> Optional[GetSnapshotFromStreamResult]:
        try:
            # Only validate if requested, so we don't have to do this constantly.
            if validateMultiStreamHeader:
                # We expect this to be a multipart stream if it's going to be a mjpeg stream.
                # If this isn't a multipart stream, get out of here.
                contentTypeLower = result.Headers.get("content-type", "").lower()
                if contentTypeLower.startswith("multipart/") is False:
                    logger.info("GetSnapshotFromStream - Failed, not correct content type: "+str(contentTypeLower))
                    return None

            # Ensure we have a response object to read from.
            responseForBodyRead = result.ResponseForBodyRead
            if responseForBodyRead is None:
                logger.warning("GetSnapshotFromStream - Failed, the result didn't have a requests lib Response object to read from.")
                return None

            # We need to read the headers for this chunk first, to find out how big the image is, and where the content type is.
            headersSearchSizeLimit = 4096
            headerBuffer = bytearray(headersSearchSizeLimit)
            headerBufferPos = 0
            useReadInto = StreamReadHelper.CanTryReadInto(responseForBodyRead.raw)

            # If the last frame read went past the end of that frame, those bytes are the start of this frame.
            carryOver = result.MultipartStreamCarryOver
            if carryOver is not None:
                result.MultipartStreamCarryOver = None
                headerBufferPos = len(carryOver)
                headerBuffer[0:headerBufferPos] = carryOver

            # Read until we find the end of the headers or hit our search limit.
            # This runs for every frame of a webcam stream, so we read in small blocks rather than lines, since urllib3 reads lines one byte at a time.
            # The headers are usually ~100 bytes, so one read almost always gets them all, and the read never waits on the next frame, since the image data follows the headers.
            # A small image can end inside this read, which is handled below by carrying the extra bytes over to the next frame read.
            c_headerReadSizeBytes = 256
            endOfAllHeadersMatch = b"\r\n\r\n"
            headerStrSize = headerBuffer.find(endOfAllHeadersMatch, 0, headerBufferPos)
            while headerStrSize == -1:
                if headerBufferPos >= headersSearchSizeLimit:
                    logger.info("GetSnapshotFromStream - Failed, no end of headers found.")
                    return None
                searchStart = max(0, headerBufferPos - len(endOfAllHeadersMatch) + 1)
                bytesRead, useReadInto = StreamReadHelper.ReadIntoByteArray(responseForBodyRead.raw, headerBuffer, headerBufferPos, min(c_headerReadSizeBytes, headersSearchSizeLimit - headerBufferPos), useReadInto)
                if bytesRead == 0:
                    logger.info("GetSnapshotFromStream - Failed, no data returned.")
                    return None
                headerBufferPos += bytesRead
                headerStrSize = headerBuffer.find(endOfAllHeadersMatch, searchStart, headerBufferPos)

            # Example --boundarydonotcross\r\nContent-Type: image/jpeg\r\nContent-Length: 48861\r\nX-Timestamp: 2122192.753042\r\n\r\n\x00!AVI1\x00\x01...
            #      or \r\n--boundarydonotcross\r\nContent-Type: image/jpeg\r\nContent-Length: 48861\r\nX-Timestamp: 2122192.753042\r\n\r\n\x00!AVI1\x00\x01...
            #      or boundarydonotcross\r\nContent-Type: image/jpeg\r\nContent-Length: 48861\r\nX-Timestamp: 2122192.753042\r\n\r\n\x00!AVI1\x00\x01...
            # The \r\n\r\n sequence ends the headers, so add 4 bytes for it to get the full header length.
            headerStrSize += 4
            if expectedBoundary is not None and not headerBuffer[:headerStrSize].lstrip(b"\r\n").startswith(b"--" + expectedBoundary + b"\r\n"):
                return None

            # Try to find the size of this chunk.
            frameSizeInt = 0
            contentType = None
            headers = headerBuffer[0:headerStrSize].split(b"\r\n")
            for header in headers:
                name, _, value = header.partition(b":")
                nameLower = name.strip().lower()
                if nameLower == b"content-type":
                    contentType = value.strip().decode(errors="ignore")

                elif nameLower == b"content-length":
                    # We found the content-length header!
                    # In some webcam servers, they add the content break --<boundary> to the content-length line.
                    # So we need to strip that off if it's there.
                    value = value.strip()
                    boundaryStart = value.find(b"--")
                    if boundaryStart != -1:
                        value = value[0:boundaryStart].strip()
                    # We have seen weird cases where there's a content-length header, but it's empty, and then there's another that has a length.
                    if len(value) == 0:
                        continue
                    frameSizeInt = int(value)

                # Break when done.
                if frameSizeInt > 0 and contentType is not None:
                    break

            if frameSizeInt <= 0 or contentType is None:
                if frameSizeInt <= 0:
                    logger.info("GetSnapshotFromStream - Failed, failed to find frame size.")
                if contentType is None:
                    logger.info("GetSnapshotFromStream - Failed, failed to find the content type.")
                return None
            if frameSizeInt > WebcamUtil.c_MaxSnapshotFrameSizeBytes:
                logger.warning("GetSnapshotFromStream - Refusing frame of %d bytes because the max is %d bytes.", frameSizeInt, WebcamUtil.c_MaxSnapshotFrameSizeBytes)
                return None

            # Since we have to pass a bytearray into the Buffer class, we need to ensure the buffer is the exact size.
            imageBuffer = bytearray(frameSizeInt)

            # If there is extra data after the headers, it's the start of the image, so move it to the start of the image buffer.
            extraBytes = headerBufferPos - headerStrSize
            imageBufferPos = min(extraBytes, frameSizeInt)
            if imageBufferPos > 0:
                imageBuffer[0:imageBufferPos] = headerBuffer[headerStrSize:headerStrSize + imageBufferPos]
            # If the image ended inside the header read, the rest belongs to the next frame. Keep it so the next frame read starts with it.
            if extraBytes > frameSizeInt:
                result.MultipartStreamCarryOver = headerBuffer[headerStrSize + frameSizeInt:headerBufferPos]

            # Read the rest of the image data, starting after what we already have, until we have the full image or hit an error.
            if imageBufferPos < frameSizeInt:
                bytesRead, useReadInto = StreamReadHelper.ReadIntoByteArrayFull(responseForBodyRead.raw, imageBuffer, imageBufferPos, frameSizeInt - imageBufferPos, useReadInto)
                if bytesRead == 0:
                    logger.info("GetSnapshotFromStream - Failed to build the rest of the image.")
                    return None
                imageBufferPos += bytesRead
            if imageBufferPos != frameSizeInt:
                logger.info("GetSnapshotFromStream - Failed to read the rest of the image frame. bytesRead: %d, expected: %d", imageBufferPos, frameSizeInt)
                return None

            # Success!
            return GetSnapshotFromStreamResult(Buffer(imageBuffer), contentType)
        except Exception as e:
            if Sentry.IsCommonHttpError(e):
                logger.debug("GetSnapshotFromStream - Failed, got a common http error while reading the stream. %s", e)
            else:
                Sentry.OnException("Failed to get fallback snapshot.", e)
        return None


    # Checks if the jpeg header info is set correctly.
    # For some webcam servers, we have seen them return jpegs that have incomplete jpeg binary header data, which breaks some image processing libs.
    # This seems to break ImageSharp, whatever Telegram uses on it's server side for processing, and even browsers from showing the image.
    # It also seems that the images returned by the Elegoo OS webcam server need this to render correctly in the browser.
    # To combat this, we will check if the image is a jpeg, and if so, ensure the header is set correctly.
    @staticmethod
    def EnsureJpegHeaderInfo(logger:logging.Logger, buf:Buffer) -> Buffer:
        return WebcamUtil.EnsureJpegHeaderInfoWithDetails(logger, buf).ImageBuffer


    @staticmethod
    def EnsureJpegHeaderInfoWithDetails(logger:logging.Logger, buf:Buffer) -> EnsureJpegHeaderInfoResult:

        # Handle the buffer.
        # In a nutshell, all jpeg images have a lot of header segments, but they must have the app0 header.
        # This header defines what sub type of image the jpeg is. It seems the app0 header is always there, but some
        # webcam servers don't set the identifier bits, which should be JFIF\0 or something like that.
        # We need to find the app0 header, and if we do, ensure the identifier is set.
        # This has to be efficient so it can run on low power hardware!
        try:
            # Check if this is a jpeg, it must start with FF D8
            bufLen = len(buf)
            rawBuffer = buf.Get()
            if bufLen < 2 or rawBuffer[0] != 0xFF or rawBuffer[1] != 0xD8:
                return EnsureJpegHeaderInfoResult(buf, WebcamUtil.c_JpegHeaderFixModeNone)

            if (
                bufLen >= 11
                and rawBuffer[2] == 0xFF
                and rawBuffer[3] == 0xE0
                and rawBuffer[4] == 0x00
                and rawBuffer[5] == 0x10
                and rawBuffer[6] == 0x4A
                and rawBuffer[7] == 0x46
                and rawBuffer[8] == 0x49
                and rawBuffer[9] == 0x46
                and rawBuffer[10] == 0
            ):
                return EnsureJpegHeaderInfoResult(buf, WebcamUtil.c_JpegHeaderFixModeNone)

            # Search the headers for the APP0
            pos = 2
            while pos < bufLen:
                # Ensure we have room and sanity check the buffer headers.
                if pos + 1 >= bufLen:
                    logger.warning("EnsureJpegHeaderInfo - Ran out of buffer before we found a jpeg APP0 header")
                    return EnsureJpegHeaderInfoResult(buf, WebcamUtil.c_JpegHeaderFixModeNone)
                if rawBuffer[pos] != 0xFF:
                    logger.error("EnsureJpegHeaderInfo - jpeg segment header didn't start with 0xff")
                    return EnsureJpegHeaderInfoResult(buf, WebcamUtil.c_JpegHeaderFixModeNone)

                # The first byte is always FF, so we only care about the second.
                segmentType = rawBuffer[pos+1]
                if segmentType == 0xDA:
                    # This is the start of the image, the headers are over.
                    # Some webcam servers, including the Elegoo CC2, send JPEGs without a JFIF APP0 marker.
                    # Add a standard JFIF APP0 segment immediately after the SOI marker.
                    newBuffer = bytearray(bufLen + len(WebcamUtil.c_JfifApp0Header))
                    newBuffer[0] = 0xFF
                    newBuffer[1] = 0xD8
                    app0End = 2 + len(WebcamUtil.c_JfifApp0Header)
                    newBuffer[2:app0End] = WebcamUtil.c_JfifApp0Header
                    newBuffer[app0End:] = rawBuffer[2:]
                    return EnsureJpegHeaderInfoResult(Buffer(newBuffer), WebcamUtil.c_JpegHeaderFixModeInsertApp0)
                elif segmentType == 0xE0:
                    # This is the APP0 header.
                    # Skip past the segment header and size bytes
                    if pos + 8 >= bufLen:
                        logger.warning("EnsureJpegHeaderInfo - Ran out of buffer while reading the jpeg APP0 header")
                        return EnsureJpegHeaderInfoResult(buf, WebcamUtil.c_JpegHeaderFixModeNone)
                    pos += 4

                    # If the identifier isn't JFIF\0, set it to the default.
                    # Note that the last byte should be 0!
                    needsChanges = (
                        rawBuffer[pos] != 0x4A
                        or rawBuffer[pos+1] != 0x46
                        or rawBuffer[pos+2] != 0x49
                        or rawBuffer[pos+3] != 0x46
                        or rawBuffer[pos+4] != 0
                    )

                    # If we don't need changes, we are done.
                    # No need to process more headers.
                    if needsChanges is False:
                        return EnsureJpegHeaderInfoResult(buf, WebcamUtil.c_JpegHeaderFixModeNone)

                    # To edit the byte array, we need a bytearray.
                    # This adds overhead, but it's required because bytes objects aren't editable.
                    editableBuffer = buf.ForceAsByteArray()
                    editableBuffer[pos:pos+5] = b"JFIF\0"

                    # Done, No need to process more headers.
                    return EnsureJpegHeaderInfoResult(buf, WebcamUtil.c_JpegHeaderFixModeSetApp0Identifier, pos)
                else:
                    # This is some other header, skip it's length.
                    # First skip past the type two bytes.
                    pos += 2
                    # Now read the length, two bytes
                    if pos + 1 >= bufLen:
                        logger.warning("EnsureJpegHeaderInfo - Ran out of buffer before we found a jpeg segment length")
                        return EnsureJpegHeaderInfoResult(buf, WebcamUtil.c_JpegHeaderFixModeNone)
                    segLen = (rawBuffer[pos] << 8) + rawBuffer[pos+1]
                    if segLen < 2:
                        logger.warning("EnsureJpegHeaderInfo - jpeg segment length was too small")
                        return EnsureJpegHeaderInfoResult(buf, WebcamUtil.c_JpegHeaderFixModeNone)
                    # Now skip past the segment length (the two length bytes are included in the length size)
                    pos += segLen

        except Exception as e:
            Sentry.OnException("WebcamUtil EnsureJpegHeaderInfo failed to handle jpeg buffer", e)
            # On a failure, return the original result, since it's still good.
            return EnsureJpegHeaderInfoResult(buf, WebcamUtil.c_JpegHeaderFixModeUnknown)

        # If we fall out of the while loop,
        logger.debug("EnsureJpegHeaderInfo excited the while loop without finding the app0 header.")
        return EnsureJpegHeaderInfoResult(buf, WebcamUtil.c_JpegHeaderFixModeNone)


    @staticmethod
    def ApplyCachedJpegHeaderInfo(logger:logging.Logger, buf:Buffer, fixMode:int, app0IdentifierStart:int = 0) -> Buffer:
        try:
            if fixMode == WebcamUtil.c_JpegHeaderFixModeNone:
                return buf

            bufLen = len(buf)
            rawBuffer = buf.Get()
            if bufLen < 2 or rawBuffer[0] != 0xFF or rawBuffer[1] != 0xD8:
                return buf

            if fixMode == WebcamUtil.c_JpegHeaderFixModeSetApp0Identifier:
                app0SegmentStart = app0IdentifierStart - 4
                if (
                    app0SegmentStart < 2
                    or app0IdentifierStart + 5 > bufLen
                    or rawBuffer[app0SegmentStart] != 0xFF
                    or rawBuffer[app0SegmentStart+1] != 0xE0
                ):
                    return WebcamUtil.EnsureJpegHeaderInfo(logger, buf)
                if (
                    rawBuffer[app0IdentifierStart] == 0x4A
                    and rawBuffer[app0IdentifierStart+1] == 0x46
                    and rawBuffer[app0IdentifierStart+2] == 0x49
                    and rawBuffer[app0IdentifierStart+3] == 0x46
                    and rawBuffer[app0IdentifierStart+4] == 0
                ):
                    return buf
                editableBuffer = buf.ForceAsByteArray()
                editableBuffer[app0IdentifierStart:app0IdentifierStart+5] = b"JFIF\0"
                return buf

            if fixMode == WebcamUtil.c_JpegHeaderFixModeInsertApp0:
                # If a later frame already has the standard APP0 marker, don't add a duplicate.
                if (
                    bufLen >= 11
                    and rawBuffer[2] == 0xFF
                    and rawBuffer[3] == 0xE0
                    and rawBuffer[4] == 0x00
                    and rawBuffer[5] == 0x10
                    and rawBuffer[6] == 0x4A
                    and rawBuffer[7] == 0x46
                    and rawBuffer[8] == 0x49
                    and rawBuffer[9] == 0x46
                    and rawBuffer[10] == 0
                ):
                    return buf
                # If it has a non-standard APP0 marker, fall back to the full parser so it can patch instead.
                if bufLen >= 4 and rawBuffer[2] == 0xFF and rawBuffer[3] == 0xE0:
                    return WebcamUtil.EnsureJpegHeaderInfo(logger, buf)
                newBuffer = bytearray(bufLen + len(WebcamUtil.c_JfifApp0Header))
                newBuffer[0] = 0xFF
                newBuffer[1] = 0xD8
                app0End = 2 + len(WebcamUtil.c_JfifApp0Header)
                newBuffer[2:app0End] = WebcamUtil.c_JfifApp0Header
                newBuffer[app0End:] = rawBuffer[2:]
                return Buffer(newBuffer)

            return WebcamUtil.EnsureJpegHeaderInfo(logger, buf)
        except Exception as e:
            Sentry.OnException("WebcamUtil ApplyCachedJpegHeaderInfo failed to handle jpeg buffer", e)
            return buf
