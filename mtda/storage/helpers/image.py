# ---------------------------------------------------------------------------
# Helper class for images
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import errno
import hashlib
import io
import os
import threading

# Local imports
import mtda.constants as CONSTS
from mtda.storage.controller import StorageController
from mtda.storage.medium import Medium, is_block_device
from mtda.storage.nbd import NbdAttachment
from mtda.utils import Size


def is_device_path(path):
    """Whether path is a block device (or will be one: device nodes may
    only appear later) rather than an image file."""
    return is_block_device(path) or path.startswith('/dev/')


def create_sparse_file(path, size, debug=None):
    """Create the sparse file at path (and its parent directories) with
    the given size if it does not exist."""
    dirname = os.path.dirname(path)
    if dirname:
        os.makedirs(dirname, mode=0o755, exist_ok=True)
    if not os.path.exists(path):
        if debug:
            debug(2, f"storage: creating sparse raw image '{path}' "
                     f"({size} bytes)")
        with open(path, "a") as f:
            os.truncate(f.fileno(), size)


def setup_storage_device(conf, default_device=None,
                         default_size=CONSTS.DEFAULTS.IMAGE_FILESIZE,
                         debug=None):
    """Resolve the 'device' of a storage: a block device (used as is, the
    returned size is None) or an image file. A missing image file is
    created as a sparse raw image of the configured 'size' (defaults to
    1GiB), existing files are preserved and the returned size reflects
    their actual size."""
    if 'file' in conf:
        raise ValueError("the 'file' setting is no longer supported, use "
                         "'device' for block devices and image files")
    path = conf.get('device', default_device)
    if not path:
        return None, None
    if is_device_path(path):
        return path, None

    file_path = os.path.realpath(path)
    size = default_size
    if 'size' in conf:
        size = Size.to_bytes(conf['size'])

    if not os.path.exists(file_path):
        create_sparse_file(file_path, size, debug)
    else:
        actual_size = os.path.getsize(file_path)
        if 'size' in conf and actual_size != size and debug:
            debug(2, f"storage: image '{file_path}' exists with size "
                     f"{actual_size} bytes (configured size {size} "
                     "bytes ignored)")
        size = actual_size

    return file_path, size


def parse_sync_interval(value):
    """Bytes of the sync-interval setting value (a size with a unit
    suffix, 0 disables the periodic syncs), raises ValueError if it is
    invalid."""
    if str(value).strip() == '0':
        return 0
    try:
        return Size.to_bytes(value)
    except ValueError as e:
        raise ValueError(f"invalid sync-interval '{value}': {e}") from e


class BmapWriteError(OSError):
    """
    base-class for all bmap-related errors
    """
    pass


class ImageTooLargeError(OSError):
    """The image does not fit on the medium it is written to."""
    pass


class Image(StorageController):

    def __init__(self, ctx, config=None, role=None):
        super().__init__(ctx, config, role)
        self.file = None
        self.size = CONSTS.DEFAULTS.IMAGE_FILESIZE
        self.handle = None
        self.bmapDict = None
        self.crtBlockRange = 0
        self.writtenBytes = 0
        self.mappedBytes = 0
        self.overlap = 0
        self.rangeChkSum = None
        self.lock = threading.Lock()
        # NBD device images are written through (not raw images)
        self._attachment = None
        # whether the copy-on-write layer is reset once written
        self._rollback = False
        # bytes written (or skipped) between two syncs of the medium (0:
        # only synced when closed) and since the last sync
        self.sync_interval = CONSTS.WRITER.SYNC_INTERVAL
        self._unsynced = 0

    def pre_configure(self):
        """Parse the settings common to the drivers writing images."""
        super().pre_configure()
        if 'sync-interval' in self.config:
            self.sync_interval = parse_sync_interval(
                self.config['sync-interval'])

    def setup_device(self, conf, default_device=None):
        self.file, size = setup_storage_device(
            conf, default_device=default_device, default_size=self.size,
            debug=self.ctx.debug)
        if size is not None:
            self.size = size
        return self.file, size

    def _close(self):
        self.ctx.debug(3, "storage.helpers.image._close()")

        result = True
        if self.handle is not None:
            handle, self.handle = self.handle, None
            self.bmapDict = None
            if self._flush(handle) is not True:
                result = False
            try:
                handle.close()
            except OSError as e:
                self.ctx.error(f"storage could not be closed: {e}")
                result = False
            if self._attachment is not None:
                if self._attachment.detach() is True:
                    self._attachment = None
                else:
                    result = False
            if self._rollback and hasattr(self, 'rollback'):
                self.rollback(ignore_missing=True)
            self._rollback = False

        self.ctx.debug(3, f"storage.helpers.image._close(): {str(result)}")
        return result

    def _flush(self, handle):
        """Write the image (handle) to the medium, returns whether it was
        written: only its data is waited for, not all the data written on
        the system (as a sync would)."""
        try:
            handle.flush()
            os.fsync(handle.fileno())
        except OSError as e:
            self.ctx.error(f"storage could not be flushed: {e}")
            return False
        return True

    def close(self):
        self.ctx.debug(3, "storage.helpers.image.close()")

        with self.lock:
            result = self._close()

        self.ctx.debug(3, f"storage.helpers.image.close(): {str(result)}")
        return result

    def _medium(self):
        return Medium(self.file)

    def _write_medium(self):
        """Medium images are written to (the medium by default)."""
        return self._medium()

    def open(self):
        self.ctx.debug(3, "storage.helpers.image.open()")
        with self.lock:
            result = True
            if self._status() == CONSTS.STORAGE.ON_HOST:
                if self.handle is None:
                    result = self._open()
        self.ctx.debug(3, f"storage.helpers.image.open(): {str(result)}")
        return result

    def _open(self):
        """Open the medium for an image to be written: raw media are
        written directly, others (qcow2) through a NBD device of the agent
        so their format is preserved."""
        medium = self._write_medium()
        try:
            path = medium.path
            if medium.format != 'raw':
                self._attachment = NbdAttachment(medium, readonly=False)
                path = self._attachment.attach()
            self.ctx.debug(2, "storage.helpers.image._open(): "
                              f"writing {medium} through {path}")
            self.handle = open(path, "r+b")
        except (OSError, RuntimeError):
            if self._attachment is not None:
                self._attachment.detach()
                self._attachment = None
            self._write_failed()
            raise
        self.handle.seek(0, 0)
        self._unsynced = 0
        self._rollback = True
        return True

    def _write_failed(self):
        """Called when the medium returned by _write_medium() could not be
        opened (to undo what it prepared for the write)."""
        pass

    def status(self):
        self.ctx.debug(3, "storage.helpers.image.status()")
        with self.lock:
            result = self._status()

        self.ctx.debug(3, f"storage.helpers.image.status(): {str(result)}")
        return result

    def _get_hasher_by_name(self):
        algo = self.bmapDict["ChecksumType"]
        if algo == 'sha256':
            return hashlib.sha256()
        elif algo == 'md5':
            return hashlib.md5()
        else:
            self.ctx.debug(1, "storage.helpers.image._get_hasher_by_name(): "
                              "unknown hash algorithm %s" % algo)
            return None

    def setBmap(self, bmapDict):
        self.bmapDict = bmapDict
        self.crtBlockRange = 0
        self.writtenBytes = 0
        self.mappedBytes = 0
        self.overlap = 0
        if bmapDict is not None:
            blocksize = bmapDict["BlockSize"]
            # bytes missing in the last block until it is full
            last_block_missing = -bmapDict["ImageSize"] % blocksize
            self.rangeChkSum = self._get_hasher_by_name()
            # the last block is not full, if the imagesize is not a multiple of the blocksize
            self.mappedBytes = bmapDict["MappedBlocksCount"] * blocksize - last_block_missing

    def supports_hotplug(self):
        return False

    def write(self, data):
        self.ctx.debug(3, "storage.helpers.image.write()")

        with self.lock:
            result = None
            if self.handle is not None:
                # Check if there is a valid bmapDict, write all data otherwise
                if self.bmapDict is not None:
                    result = self._write_with_bmap(data)
                else:
                    # No bmap
                    result = self._write_data(data)
                    self.notify_write(size=len(data))

        self.ctx.debug(3, f"storage.helpers.image.write(): {str(result)}")
        return result

    def _write_with_bmap(self, data):
        cur_range = self.bmapDict["BlockMap"][self.crtBlockRange]
        blksize = self.bmapDict["BlockSize"]
        imageBytes = self.bmapDict["ImageSize"]
        # offset within the data buffer
        offset = 0
        # remaining bytes in data buffer
        remaining = len(data) - offset
        while remaining:
            writtenBlocks = self.writtenBytes // blksize
            if writtenBlocks > cur_range["last"]:
                self.crtBlockRange += 1
                cur_range = self.bmapDict["BlockMap"][self.crtBlockRange]

            if writtenBlocks >= cur_range["first"]:
                # bmap ranges are inclusive. Exclusive ranges like [from, to)
                # are easier to handle, hence add one block
                cur_last_block = cur_range["last"] + 1
                end = min(remaining, (cur_last_block - writtenBlocks) * blksize - self.overlap)
                nbytes = self._write_with_chksum(data[offset:offset + end])
                # either we completed our range, or we are at the end of the image
                if self.writtenBytes + nbytes in [cur_last_block * blksize, imageBytes]:
                    self._validate_and_reset_range()
                self.notify_write(size=nbytes, mapped=self.mappedBytes)
            else:
                # the range already got incremented, hence we need to iterate
                # until the begin of the current range
                nbytes = min(remaining,
                             (cur_range["first"] - writtenBlocks)
                             * blksize - self.overlap)
                self._seek_forward(nbytes)
                self.notify_write(seek=nbytes, mapped=self.mappedBytes)
            self.writtenBytes += nbytes
            self.overlap = self.writtenBytes % blksize
            offset += nbytes
            remaining -= nbytes

        return offset

    def _validate_and_reset_range(self):
        if not self.rangeChkSum:
            return
        cur_range = self.bmapDict["BlockMap"][self.crtBlockRange]
        first = cur_range['first']
        last = cur_range['last']
        obs_chksum = self.rangeChkSum.hexdigest()
        exp_chksum = cur_range['chksum']
        self.ctx.debug(2, "storage.helpers.image._validate_and_reset_range(): "
                          f"checksum of range {first}:{last} is {obs_chksum}")
        if exp_chksum == obs_chksum:
            self.rangeChkSum = self._get_hasher_by_name()
            return
        raise BmapWriteError(
            "checksum mismatch for blocks range %d-%d: "
            "calculated %s, should be %s"
            % (first, last, obs_chksum, exp_chksum))

    def _write_with_chksum(self, data):
        if self.rangeChkSum:
            self.rangeChkSum.update(data)
        result = self._write_data(data)
        return result

    def _write_data(self, data):
        end = self.handle.tell() + len(data)
        try:
            result = self.handle.write(data)
        except OSError as e:
            raise self._write_error(e, end) from e
        self._written(len(data))
        return result

    def _seek_forward(self, nbytes):
        end = self.handle.tell() + nbytes
        try:
            self.handle.seek(nbytes, io.SEEK_CUR)
        except OSError as e:
            raise self._write_error(e, end) from e
        self._written(nbytes)

    def _written(self, nbytes):
        """Account for nbytes written or skipped: the medium is synced
        every sync_interval bytes so that little data is left to write
        when the image is closed (or its write aborted) and the progress
        reported matches what is on the medium. Raises OSError if the
        medium could not be synced (as a write error)."""
        if not self.sync_interval:
            return
        self._unsynced += nbytes
        if self._unsynced < self.sync_interval:
            return
        self._unsynced %= self.sync_interval
        self.handle.flush()
        os.fdatasync(self.handle.fileno())

    def _write_error(self, error, end):
        """Error to report for error, raised writing or skipping data up to
        end: the image is larger than the medium if end is past the end of
        the medium (a device, regular files grow), error otherwise."""
        if error.errno not in (errno.EINVAL, errno.ENOSPC, errno.EFBIG):
            return error
        try:
            size = os.lseek(self.handle.fileno(), 0, os.SEEK_END)
        except OSError:
            return error
        if end <= size:
            return error
        return ImageTooLargeError('image larger than the shared storage '
                                  f'({size} bytes)')
