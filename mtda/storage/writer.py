# ---------------------------------------------------------------------------
# Writer to shared storage devices
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import bz2
import threading
import mtda.constants as CONSTS
import time
import zlib
import zstandard as zstd
import lzma

from mtda.exceptions import RetryException


class AsyncImageWriter:
    """Writes images to the storage driver from a background thread and
    reports its progress as events of the storage service it belongs to
    (service), and the end of the write through service.write_finished()
    (the service publishes it). Not a driver: it keeps
    the agent (self.mtda) to record the activity of the writing session,
    unlike drivers which only get a DriverContext."""

    def __init__(self, mtda, storage, compression=CONSTS.IMAGE.RAW, *,
                 service):
        self.mtda = mtda
        self.storage = storage
        self.service = service
        self.compression = compression
        self._blksz = CONSTS.WRITER.WRITE_SIZE
        self._exiting = False
        self._failed = False
        # why the last write failed (None if it did not or for no reason)
        self._fail_reason = None
        self._session = None
        self._size = 0
        self._socket = None
        self._stream = None
        self._thread = None
        self._receiving = False
        # an image is being written (from start() until its end was
        # reported to the service)
        self._writing = False
        self._written = 0
        self._seeked = 0
        # number of mapped bytes, if available
        self._mapped = 0
        self._reported = (0, 0)
        self._zdec = None

    @property
    def compression(self):
        self.mtda.debug(3, "storage.writer.compression.get()")

        result = self._compression

        self.mtda.debug(3, f"storage.writer.compression.get(): {str(result)}")
        return result

    @compression.setter
    def compression(self, compression):
        self.mtda.debug(3, "storage.writer.compression.set()")

        compression = CONSTS.IMAGE(compression)
        if compression == CONSTS.IMAGE.RAW:
            self._write = self.write_raw
        elif compression == CONSTS.IMAGE.BZ2:
            self._write = self.write_bz2
        elif compression == CONSTS.IMAGE.GZ:
            self._write = self.write_gz
        elif compression == CONSTS.IMAGE.ZST:
            self._write = self.write_zst
        elif compression == CONSTS.IMAGE.XZ:
            self._write = self.write_xz
        else:
            raise ValueError("unsupported image compression!")
        self._compression = compression

        result = compression
        self.mtda.debug(3, f"storage.writer.compression.set(): {str(result)}")

    def enqueue(self, data, callback=None):
        self.mtda.debug(3, "mtda.storage.writer.enqueue()")

        result = None
        if self._stream is not None:
            result = self._stream.push(data, callback)

        self.mtda.debug(3, f"storage.writer.enqueue(): {result}")
        return result

    @property
    def failed(self):
        return self._failed

    @property
    def writing(self):
        """Whether an image is being written (its end was not reported to
        the service yet)."""
        return self._writing

    @property
    def fail_reason(self):
        """Why the last write failed, None if it did not or for no known
        reason."""
        return self._fail_reason

    def flush(self, size):
        self.mtda.debug(3, "mtda.storage.writer.flush()")

        self._receiving = False
        self._size = size

        if self._thread is not None:
            self.mtda.debug(2, "storage.writer.flush(): waiting on thread...")
            self._thread.join()
        result = not self._failed

        self.mtda.debug(3, f"storage.writer.flush(): {result}")
        return result

    def start(self, session, size, stream):
        self.mtda.debug(3, "mtda.storage.writer.start()")

        self._session = session
        self._size = size
        self._stream = stream
        self._exiting = False
        self._fail_reason = None
        self._zdec = None
        self._written = 0
        self._seeked = 0
        self._mapped = 0

        result = stream.prepare()
        self._writing = True
        self._thread = threading.Thread(target=self.worker,
                                        daemon=True, name='writer')
        self._thread.start()

        self.mtda.debug(3, f"storage.writer.start(): {result}")
        return result

    def abort(self):
        """Abort the write of the image (if any) without waiting for its
        end: the end of the image received from now on is not taken for a
        complete write. Returns the thread of the write (None if none),
        ended once the end of the write was reported."""
        self._exiting = True
        stream = self._stream
        if stream is not None:
            stream.close()
        return self._thread

    def stop(self):
        """Abort the write of the image (if any) and wait for its end:
        the end of the image received from now on is not taken for a
        complete write."""
        self.mtda.debug(3, "storage.writer.stop()")

        result = None
        thread = self.abort()
        if thread is not None and thread is not threading.current_thread():
            self.mtda.debug(2, "storage.writer.stop(): waiting on thread...")
            thread.join()

        self.mtda.debug(2, "storage.writer.stop(): all done")

        if self._thread is thread:
            self._thread = None
            self._zdec = None

        self.mtda.debug(3, f"storage.writer.stop(): {result}")
        return result

    def notify_write(self, size=0, seek=0, mapped=0, force=False):
        self._written += size
        self._seeked += seek
        # mapped is not expected to change on write, but we need to
        # cache it, as not all callers provide that information.
        if mapped:
            self._mapped = mapped

        now = time.monotonic()
        elapsed = now - self._last_notification
        if force is False and elapsed < CONSTS.WRITER.NOTIFY_SECONDS:
            return

        mtda = self.mtda
        mtda.session_ping(self._session)

        speed = (self._written - self._last_written) / elapsed
        # If we have information about the output data stream, we use that for progress
        # reporting (seeking is free). If we don't have it, report input stream progress
        if self._mapped:
            details = f'{self._written} {self._mapped} {speed} {self.written}'
        else:
            details = f'{self._received} {self._size} {speed} {self.written}'

        self.mtda.debug(2, "storage.writer.notify_write(): "
                           f"progress event: {details}")
        self._event(f'{CONSTS.STORAGE.WRITING} {details}')
        self._last_notification = now
        self._last_written = self._written
        self._reported = (self._received, self._written)

    def _event(self, status, reason=""):
        self.service.event(status, reason)

    def worker(self):
        self.mtda.debug(3, "storage.writer.worker()")

        mtda = self.mtda
        tries = CONSTS.WRITER.RECV_RETRIES
        fail_reason = ""
        self._failed = True
        self._last_notification = time.monotonic()
        self._last_written = 0
        self._received = 0
        self._receiving = True
        self._reported = (0, 0)
        self._written = 0
        idle_since = time.monotonic()
        while self._exiting is False:
            try:
                # poll often enough to report the progress made once the
                # data stopped coming (the throttling of notify_write()
                # may have skipped the last updates, and a sender
                # waiting for them would never send more)
                chunk = self._stream.pop(CONSTS.WRITER.NOTIFY_SECONDS)
                idle_since = time.monotonic()
                if len(chunk) == 0:
                    if self._exiting:
                        # the end of the stream closed by stop()
                        break
                    mtda.debug(2, "storage.writer.worker(): empty chunk "
                                  "transfer complete")
                    self._failed = False
                    break
                self._received += len(chunk)

                tries = CONSTS.WRITER.RECV_RETRIES
                self._write(chunk)

            except RetryException:
                if self._reported != (self._received, self._written):
                    self.notify_write(force=True)
                if self._receiving is True:
                    now = time.monotonic()
                    if now - idle_since < CONSTS.WRITER.RECV_TIMEOUT:
                        continue
                    idle_since = now
                tries = tries - 1
                if self._receiving is False:
                    if self._size > 0 and self._received == self._size:
                        mtda.debug(2, "storage.writer.worker(): "
                                      "transfer complete")
                        break
                    mtda.debug(1, "storage.writer.worker(): "
                                  "incomplete transfer")
                    tries = 0

                retries = ""
                if tries > 0:
                    retries = f" {tries} retries left "

                total = ""
                if self._size > 0:
                    total = f" / {self._size}"

                mtda.debug(1, f"storage.writer.worker(): timeout!{retries} "
                              f"(recv'd {self._received}{total})")

                if tries == 0:
                    self._failed = True
                    fail_reason = "too many retries"
                    break

            except Exception as e:
                import traceback
                self._failed = True
                fail_reason = str(e)
                mtda.debug(1, f"storage.writer.worker(): {e}")
                mtda.debug(1, traceback.format_exc())
                break

        self._receiving = False
        if self._failed and self._exiting and not fail_reason:
            fail_reason = "aborted"
        self._fail_reason = (fail_reason or None) if self._failed else None

        if self._stream:
            self._stream.close()
            self._stream = None

        # Issue a write event to notify subscribers about final counters
        # This needs to happen before the INITIALIZED / CORRUPTED event
        # (published by the service, see write_finished()), as this is
        # used to inform the subscribers about termination of the write
        # operation.
        self.notify_write(force=True)
        if self._failed is not False:
            mtda.debug(1, "storage.writer.worker(): "
                          "write or decompression error!")
        self._writing = False
        self.service.write_finished(not self._failed, fail_reason or None)

        mtda.debug(3, "storage.writer.worker(): exit")

    def write_raw(self, data):
        self.mtda.debug(3, "storage.writer.write_raw()")

        result = None
        try:
            result = self.storage.write(data)
        except OSError as e:
            self.mtda.debug(1, f"storage.writer.write_raw(): {e}")
            raise

        self.mtda.debug(3, f"storage.writer.write_raw(): {str(result)}")
        return result

    def write_gz(self, data):
        self.mtda.debug(3, "storage.writer.write_gz()")

        # Create a zlib decompressor when called for the first time
        if self._zdec is None:
            self._zdec = zlib.decompressobj(16+zlib.MAX_WBITS)

        try:
            cont = True
            result = None
            while cont is True:
                uncompressed = self._zdec.decompress(data, self._blksz)
                data = self._zdec.unconsumed_tail
                cont = len(data) > 0
                result = self.storage.write(uncompressed)
        except (OSError, zlib.error) as e:
            self.mtda.debug(1, f"storage.writer.write_gz(): {e}")
            raise

        self.mtda.debug(3, f"storage.writer.write_gz(): {str(result)}")
        return result

    def write_bz2(self, data):
        self.mtda.debug(3, "storage.writer.write_bz2()")

        # Create a bz2 decompressor when called for the first time
        if self._zdec is None:
            self._zdec = bz2.BZ2Decompressor()

        try:
            cont = True
            result = None
            while cont is True:
                uncompressed = self._zdec.decompress(data, self._blksz)
                result = self.storage.write(uncompressed)
                cont = self._zdec.needs_input is False
                data = b''
        except EOFError:
            result = 0
        except OSError as e:
            self.mtda.debug(1, f"storage.writer.write_bz2(): {e}")
            raise

        self.mtda.debug(3, f"storage.writer.write_bz2(): {str(result)}")
        return result

    def write_zst(self, data):
        self.mtda.debug(3, "storage.writer.write_zst()")

        result = None
        # Create a decompressor when called for the first time
        if self._zdec is None:
            dctx = zstd.ZstdDecompressor()
            self._zdec = dctx.stream_writer(self.storage)
        try:
            result = self._zdec.write(data)
        except OSError as e:
            self.mtda.debug(1, f"storage.writer.write_zst(): {e}")
            raise

        self.mtda.debug(3, f"storage.writer.write_zst(): {str(result)}")
        return result

    def write_xz(self, data):
        self.mtda.debug(3, "storage.writer.write_xz()")

        # Create a xz decompressor when called for the first time
        if self._zdec is None:
            self._zdec = lzma.LZMADecompressor()

        try:
            cont = True
            result = None
            while cont is True:
                uncompressed = self._zdec.decompress(data, self._blksz)
                result = self.storage.write(uncompressed)
                cont = self._zdec.needs_input is False
                data = b''
        except EOFError:
            result = 0
        except OSError as e:
            self.mtda.debug(1, f"storage.writer.write_xz(): {e}")
            raise

        self.mtda.debug(3, f"storage.writer.write_xz(): {str(result)}")
        return result

    @property
    def written(self):
        """
        All processed bytes
        """
        return self._written + self._seeked
