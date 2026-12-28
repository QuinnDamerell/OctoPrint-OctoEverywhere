import collections
import logging
import threading
import time
from typing import Deque, Optional

import urllib3.exceptions

from .buffer import Buffer, BufferOrNone
from .httpresult import HttpResult
from .sentry import Sentry
from .memorymanager import MemoryManager
from .streamreadhelper import StreamReadHelper


class HttpBodyReadError(Exception):
    """The local server did not finish its response. Never send a clean end-of-body."""


# This class can be used to read any Request.Response object stream, no matter the content type.
# The point of this class is that when a read call is made, it will always wait for an accumulation time before returning data.
# If there is no data to be returned, it will block until there is data, and then wait for the accumulation time.
#
# The special behavior of this class is that if there's data to be returned, it will always return it after the accumulation time.
# Where as in contrast to a normal read, we might accumulate data but then get stuck in a read call waiting for more data.
#
# For example,
#     Read is called, there's 10 bytes available to read.
#     The 10 bytes is read from the request, but we want to accumulate for 10ms, so we call read on the request again.
#     The server doesn't send more data for 1 minute, like in an event stream.
#   In this example, we have the 10 bytes of data, but it's blocked waiting for the request read before it can be returned.
#
class HttpStreamAccumulationReader:

    # After being constructed the reading starts immediately.
    # This class must be disposed of properly to stop the read thread.
    def __init__(self, logger:logging.Logger, streamId:int, httpResult:HttpResult, accumulationTimeSec:float, maxReturnBufferSizeBytes:Optional[int]=None, maxPendingBufferSizeBytes:Optional[int]=None):
        self.Logger = logger
        self.StreamId = streamId
        self.AccumulationTimeSec = accumulationTimeSec

        # We need this max size to ensure the read loop doesn't read a buffer that's too large for the read call to return.
        if maxReturnBufferSizeBytes is None:
            maxReturnBufferSizeBytes = MemoryManager.HttpStreamAccumulationReader_MaxReturnBufferSizeBytes
        if maxReturnBufferSizeBytes > MemoryManager.Global_MaxSingleChunkSizeBytes:
            self.Logger.error(f"{self.getLogMsgPrefix()} maxReturnBufferSizeBytes of {maxReturnBufferSizeBytes} bytes is larger than the global max single chunk size of {MemoryManager.Global_MaxSingleChunkSizeBytes} bytes. This may cause issues. Setting it to the global max.")
            maxReturnBufferSizeBytes = MemoryManager.Global_MaxSingleChunkSizeBytes
        self.MaxReturnBufferSizeBytes = maxReturnBufferSizeBytes
        self.MaxPendingBufferSizeBytes = maxPendingBufferSizeBytes if maxPendingBufferSizeBytes is not None else MemoryManager.HttpStreamAccumulationReader_MaxPendingBufferSizeBytes

        # We use a list so we can efficiently append all of the pending buffers at once when they are being sent.
        self.BufferList:Deque[bytes] = collections.deque()
        self.BufferListPendingSize:int = 0
        self.BufferLock = threading.Lock()
        self.BufferDataReadyEvent = threading.Event()

        # Set to true when the read is done either from the end of the body or an error.
        # Once true, it will never read again, but we do need to process the BufferList
        self.ReadComplete = False
        self.ReadFailed = False

        # Set when this object has been told to close.
        self.IsClosed = False

        # Event used for back-pressure signaling from consumer to producer.
        # When the pending buffer exceeds the max, the producer waits on this event
        # instead of sleeping a fixed duration, so it resumes as soon as the consumer
        # drains enough data.
        self.BackpressureRelievedEvent = threading.Event()

        # Stats
        self.OpenedTimeSec = time.time()
        self.SocketReads = 0
        self.OctoStreamReads = 0
        self.TotalBytesRead = 0

        # Cache this so we don't have to read each time.
        self.ShouldDebugLog = self.Logger.isEnabledFor(logging.DEBUG)

        # Ensure we have something to read
        self.ResponseBody = httpResult.ResponseForBodyRead
        if self.ResponseBody is None:
            raise Exception("HttpStreamAccumulationReader was called with a httpResult that has not Response object to read from.")

        # This reader can also be used without a WebStream HTTP helper.
        StreamReadHelper.PrepareForInterrupt(self.ResponseBody.raw)

        # Start the read thread.
        self.debugLog("Starting read thread.")
        self.ReadThread = threading.Thread(target=self.readThreadWorker)
        # Mark it as a daemon to prevent it from stopping PY from shutting down the process if it's the only thread running.
        self.ReadThread.daemon = True
        self.ReadThread.start()
        # From now on only the worker may close the response, even if the
        # stream thread exits via an exception while read1() is blocked.
        httpResult.SetResponseReader(self._InterruptBodyRead)


    # Called on the shared websocket thread. Never block on the socket or join
    # the reader here. Waking the consumer lets its HttpResult context exit.
    def CloseAsync(self) -> None:
        with self.BufferLock:
            self.IsClosed = True
            self.BufferDataReadyEvent.set()
            self.BackpressureRelievedEvent.set()


    # Called on the HTTP stream thread after the consumer finishes. Wake a
    # blocked read, but don't close http.client's file from under read1().
    def _InterruptBodyRead(self) -> None:
        self.CloseAsync()
        if self.ReadComplete or self.ResponseBody is None:
            return
        StreamReadHelper.InterruptRead(self.ResponseBody.raw)


    # Reads up to the max buffer size, and will always wait for accumulation.
    #
    # If data is ready, it will wait the accumulation time, gather all ready data, and return it.
    # If no data is ready, it will block until data is ready, and then wait for accumulation time, gather all data, and return it.
    # If the HTTP body read is complete and there's no more data, it will will return None.
    #
    # If a timeout is set, if the timeout is hit before any data is ready, it will return None.
    def Read(self, timeoutSec:Optional[float]=None) -> BufferOrNone:

        # Just as a sanity check, we will define the max amount of time we will wait for one chunk.
        # This will make sure we don't get stuck in a loop if there are any bugs.
        maxReadTimeSec = 20 * 60 * 60 # 20 hours

        # Validate the timeout.
        if timeoutSec is not None and (timeoutSec < 0 or timeoutSec > self.AccumulationTimeSec):
            raise Exception(f"HttpStreamAccumulationReader.Read was called with an invalid timeoutSec of {timeoutSec}. It must be None or between 0 and the accumulation time of {self.AccumulationTimeSec} seconds.")

        try:
            readCallStartTimeSec = time.time()
            accumulatedBufferList:Optional[Deque[bytes]] = None
            accumulatedBufferListSizeBytes = 0
            mustReturnAccumulatedBuffers = False
            firstAccumulatedBufferTime = None
            isFirstLoopRun = True

            # Note the read
            self.OctoStreamReads += 1

            # Since we will always sleep for at least the min time, there's no need to do work until the min time is meet.
            # If we did do the loop, we would just end up spinning and sleeping again.
            time.sleep(self.AccumulationTimeSec)

            # Try to read a chunk or wait for the read to be done.
            # Only try to read while the stream is open.
            while self.IsClosed is False:

                # First, sanity check we haven't been running forever.
                loopStartNow = time.time()
                if loopStartNow - readCallStartTimeSec > maxReadTimeSec:
                    raise Exception(f"HttpStreamAccumulationReader has been waiting for a chunk for {maxReadTimeSec} seconds. This is an error.")

                # Check for a read timeout, if we hit it, break.
                # This will return whatever we have accumulated so far, which might be empty, which means the read is done.
                if timeoutSec is not None and loopStartNow - readCallStartTimeSec > timeoutSec:
                    self.debugLog(f"Read timeout of {timeoutSec} seconds hit in HttpStreamAccumulationReader.Read.")
                    break

                # Next, check to see if there are new buffers to add to our accumulation list.
                with self.BufferLock:
                    # Snapshot EOF together with the queue. A producer appending
                    # its final bytes and EOF just after this lock must wake us.
                    readComplete = self.ReadComplete
                    if len(self.BufferList) > 0:
                        # There are buffers to read!

                        # If the pending size + our accumulated size is under the max, take them all.
                        if accumulatedBufferListSizeBytes + self.BufferListPendingSize < self.MaxReturnBufferSizeBytes:
                            if accumulatedBufferList is None:
                                accumulatedBufferList = self.BufferList
                            else:
                                accumulatedBufferList += self.BufferList
                            accumulatedBufferListSizeBytes += self.BufferListPendingSize

                            # Reset the pending list.
                            self.BufferList = collections.deque()
                            self.BufferListPendingSize = 0

                        else:
                            # If we are here, the pending buffers are larger than our max size.

                            # This is an important flag, it means that we need to return what we currently have because the next buffer will put us over the max.
                            mustReturnAccumulatedBuffers = True

                            # We need to only take as many as we can up to the max size.
                            while accumulatedBufferListSizeBytes < self.MaxReturnBufferSizeBytes and len(self.BufferList) > 0:

                                # See how big the next buffer is.
                                nextBuffer = self.BufferList[0]
                                nextBufferSize = len(nextBuffer)
                                if accumulatedBufferListSizeBytes + nextBufferSize > self.MaxReturnBufferSizeBytes:
                                    # It's too big, we are done.
                                    break

                                # We can take this entire buffer.
                                if accumulatedBufferList is None:
                                    accumulatedBufferList = collections.deque()
                                    accumulatedBufferList.append(nextBuffer)
                                else:
                                    accumulatedBufferList.append(nextBuffer)
                                accumulatedBufferListSizeBytes += nextBufferSize

                                # Remove it from the pending list.
                                self.BufferList.popleft()
                                self.BufferListPendingSize -= nextBufferSize

                        # Signal the producer that buffer space has been freed, relieving back-pressure.
                        self.BackpressureRelievedEvent.set()

                        # Before we clear it under lock, always check to see if the isClosed flag is set.
                        # This ensures we don't miss the close flag before we clear the event and wait on it again.
                        if self.IsClosed:
                            # If we are closed, return None to end the read.
                            return None

                        # Clear the event under lock, so we don't miss a new set.
                        self.BufferDataReadyEvent.clear()

                #
                # We are done accumulating new buffers, if any.

                # The first time we get any buffers, we need to start the accumulation timer.
                if accumulatedBufferList is not None and firstAccumulatedBufferTime is None:
                    firstAccumulatedBufferTime = loopStartNow

                # If we have chunks check if we are done.
                # There are three cases:
                #    1. We have to return the accumulated buffers because the next buffer would put us over the max size.
                #    2. If this is the first loop run. Since we always sleep for the accumulation time before starting the loop, if the first run picked up buffers, we are done.
                #    3. If it's not the first loop run, We have been accumulating for longer than the accumulation time.
                if accumulatedBufferList is not None:
                    # This should be impossible due to the above check, but sanity check it.
                    if firstAccumulatedBufferTime is None:
                        raise Exception("Internal error in HttpStreamAccumulationReader.Read: firstAccumulatedBufferTime is None but accumulatedBufferList is not None.")
                    if mustReturnAccumulatedBuffers or isFirstLoopRun or loopStartNow - firstAccumulatedBufferTime >= self.AccumulationTimeSec:
                        break
                isFirstLoopRun = False

                # AFTER we have accumulated the buffers, we need to check to see if the read is complete.
                # This must be done after to ensure that any last buffers are read.
                if readComplete:
                    break

                # If we are here, we need to wait for more data or the accumulation time.
                # If we already got the first buffer, we know how long we need to wait for accumulation.
                # So there's no need to wait on the event, which might wake us up multiple times in the accumulation time.
                now = time.time()
                if accumulatedBufferList is not None:
                    if firstAccumulatedBufferTime is None:
                        raise Exception("Internal error in HttpStreamAccumulationReader.Read: firstAccumulatedBufferTime is None but accumulatedBufferList is not None.")
                    elapsedAccumulationTimeSec = now - firstAccumulatedBufferTime
                    remainingAccumulationTimeSec = self.AccumulationTimeSec - elapsedAccumulationTimeSec
                    if remainingAccumulationTimeSec > 0:
                        time.sleep(remainingAccumulationTimeSec)
                    # Run the loop again to pick up any new buffers and then return whatever we have.
                    continue

                # If we have no buffers, we need to wait.
                sleepTimeSec = maxReadTimeSec
                if timeoutSec is not None:
                    elapsedSec = now - readCallStartTimeSec
                    remainingTimeoutSec = timeoutSec - elapsedSec
                    sleepTimeSec = min(sleepTimeSec, remainingTimeoutSec)
                if sleepTimeSec > 0:
                    self.BufferDataReadyEvent.wait(sleepTimeSec)

            # If we broke out of the loop, 3 things could have happened:
            #    1. We have accumulated buffers to return.
            #    2. The read is complete.
            #    3. We hit a timeout.
            if accumulatedBufferList is None:
                return None

            # Optimize for the single chunk scenario.
            if len(accumulatedBufferList) == 1:
                return Buffer(accumulatedBufferList[0])

            # Append all of the chunks together and return the buffer!
            # We use this method to efficiently copy memory from multiple buffers into one.
            totalLength = sum(len(b) for b in accumulatedBufferList)

            # Allocate a buffer to hold all of the chunks.
            finalBuffer = bytearray(totalLength)
            offset = 0
            for buffer in accumulatedBufferList:
                view = memoryview(buffer)
                with view:
                    finalBuffer[offset:offset + len(view)] = view
                    offset += len(view)

            # Sanity check
            if len(finalBuffer) != totalLength:
                raise Exception(f"Final appended buffer was {len(finalBuffer)} but it should have been {totalLength}")

            # Return!
            return Buffer(finalBuffer)

        except Exception as e:
            if self.IsClosed:
                return None
            Sentry.OnException(self.getLogMsgPrefix()+ " exception thrown in HttpStreamAccumulationReader. Ending body read.", e)
            raise HttpBodyReadError() from e


    def debugLog(self, msg:str) -> None:
        # This should be as fast as possible when debug logging is disabled.
        if not self.ShouldDebugLog:
            return
        self.Logger.debug("%s %s", self.getLogMsgPrefix(), msg)


    def getLogMsgPrefix(self) -> str:
        return f"[HttpStreamAccumulationReader-{self.StreamId}]"


    # This is the read thread, where the actual reading from the HTTP response happens.
    def readThreadWorker(self):
        failed = False
        try:
            self.debugLog("Read thread starting")

            # Get the response to read from.
            response = self.ResponseBody
            if response is None:
                raise Exception("HttpStreamAccumulationReader was called with a httpResult that has not Response object to read from.")

            # Ensure the response raw object has a read1 function.
            useRead1 = StreamReadHelper.CanTryRead1(response.raw)
            if not useRead1:
                self.Logger.info(f"{self.getLogMsgPrefix()} Warning: response.raw does not have read1 function, falling back to read. This may impact performance.")

            # Loop until the stream is closed.
            while self.IsClosed is False:

                if useRead1:
                    # Read1 is the magic function we need. If there's already a buffer to be read, it will return it up to the size we request.
                    # If not, it will make one OS function call to block until there's anything, and then will return it.
                    # This is exactly what we want here.
                    #
                    # We use the max read size so we basically read as much as we can in one call. Since we are sleeping for the accumulation time before each read,
                    # we need to make sure we read a sufficient amount of data each time to keep up.
                    chunk = StreamReadHelper.Read1(response.raw, self.MaxReturnBufferSizeBytes)
                else:
                    # According to Google some wrappers of the raw object won't have read1, so we fall back to read.
                    # Since read blocks until the requested size is read or the body is done, we read in smaller chunks.
                    chunk = response.raw.read(1024)

                if not chunk:
                    # If nothing is returned, the body read is complete.
                    self.debugLog("Read thread reached clean end of body stream.")
                    break

                # Append the chunk to the buffer list.
                with self.BufferLock:
                    if self.IsClosed:
                        break
                    self.BufferList.append(chunk)
                    bufferLen = len(chunk)
                    self.BufferListPendingSize += bufferLen

                    # Update stats.
                    self.SocketReads += 1
                    self.TotalBytesRead += len(chunk)

                    # This should be impossible due to the read1 size, but sanity check it.
                    if bufferLen > self.MaxReturnBufferSizeBytes:
                        raise Exception(f"The unknown body chunk read thread read a chunk larger than the max single chunk size of {self.MaxReturnBufferSizeBytes} bytes! Read size: {bufferLen} bytes.")

                    # Let the consumer know we have data ready to be read!
                    self.BufferDataReadyEvent.set()

                    # Important! Since our sending websocket logic will block if there's too much back pressure on sending on the WS,
                    # We must also bound this pending buffer size so it doesn't eat memory just accumulating buffers that can't be sent.
                    # We use an event-based approach: the consumer signals BackpressureRelievedEvent when it drains data,
                    # allowing the producer to resume immediately instead of sleeping a fixed duration.
                    while self.IsClosed is False and self.BufferListPendingSize > self.MaxPendingBufferSizeBytes:
                        if self.Logger.isEnabledFor(logging.DEBUG):
                            self.Logger.debug(f"{self.getLogMsgPrefix()} Pending buffer size of {self.BufferListPendingSize/1024.0/1024.0} MB exceeds the max of {self.MaxPendingBufferSizeBytes/1024.0/1024.0} MB. Waiting for consumer to drain buffer." )
                        self.BackpressureRelievedEvent.clear()
                        self.BufferLock.release()
                        self.BackpressureRelievedEvent.wait(timeout=0.5)
                        self.BufferLock.acquire() #pylint: disable=consider-using-with

            # When the loop exits, the body read is complete and the stream is closed.

        except (urllib3.exceptions.HTTPError, OSError) as e:
            if not self.IsClosed:
                failed = True
                self.Logger.info(f"{self.getLogMsgPrefix()} Upstream HTTP read failed ({type(e).__name__}).")
        except Exception as e:
            if not self.IsClosed:
                failed = True
                Sentry.OnException(self.getLogMsgPrefix()+ " exception thrown in HttpStreamAccumulationReader", e)
        finally:
            # Set the event to break the stream read wait, so it will shutdown.
            # Call set under lock, to ensure the other thread doesn't clear it without us seeing it.
            with self.BufferLock:
                # Ensure we always set this flag, so the web stream will know the body read is done.
                self.ReadFailed = failed
                self.ReadComplete = True
                self.BufferDataReadyEvent.set()

            # Some socket wrappers don't immediately interrupt a blocking
            # read on shutdown. Always release the connection here, never in
            # a competing close thread or on the shared websocket thread.
            if self.ResponseBody is not None:
                try:
                    self.ResponseBody.close()
                except Exception as e:
                    self.Logger.info(f"{self.getLogMsgPrefix()} HTTP response close failed ({type(e).__name__}).")

            try:
                runTimeSec = time.time() - self.OpenedTimeSec
                if self.Logger.isEnabledFor(logging.DEBUG):
                    self.Logger.debug(f"{self.getLogMsgPrefix()} Read thread exited. Run Time: {runTimeSec:.2f} sec, SocketReads: {self.SocketReads}, OctoStreamReads: {self.OctoStreamReads}, TotalBytesRead: {self.TotalBytesRead/1024.0:.2f} KB")
            except Exception:
                pass
