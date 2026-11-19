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
import hashlib
import io
import os
import subprocess
import threading

# Local imports
import mtda.constants as CONSTS
from mtda.storage.controller import StorageController
from mtda.storage.medium import Medium
from mtda.storage.nbd import NbdAttachment
from mtda.utils import Size


def setup_storage_file(conf, default_file=None,
                       default_size=CONSTS.DEFAULTS.IMAGE_FILESIZE,
                       debug=None):
    """Resolve file path, parse size, create parent directories, and ensure
    a sparse raw image exists with the configured size (defaults to 1GiB).
    If the file already exists, it is preserved and the returned size reflects
    the actual file size."""
    file_path = conf.get('file', default_file)
    if not file_path:
        return None, None

    file_path = os.path.realpath(file_path)
    size = default_size
    if 'size' in conf:
        size = Size.to_bytes(conf['size'])

    dirname = os.path.dirname(file_path)
    if dirname:
        os.makedirs(dirname, mode=0o755, exist_ok=True)

    if not os.path.exists(file_path):
        if debug:
            debug(2, f"storage: creating sparse raw image '{file_path}' "
                     f"({size} bytes)")
        with open(file_path, "a") as f:
            os.truncate(f.fileno(), size)
    else:
        actual_size = os.path.getsize(file_path)
        if 'size' in conf and actual_size != size and debug:
            debug(2, f"storage: image '{file_path}' exists with size "
                     f"{actual_size} bytes (configured size {size} "
                     "bytes ignored)")
        size = actual_size

    return file_path, size


class BmapWriteError(OSError):
    """
    base-class for all bmap-related errors
    """
    pass


class Image(StorageController):

    def __init__(self, mtda, config=None, role=None):
        super().__init__(mtda, config, role)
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

    def setup_file(self, conf, default_file=None):
        self.file, self.size = setup_storage_file(
            conf, default_file=default_file, default_size=self.size,
            debug=self.mtda.debug)
        return self.file, self.size

    def _close(self):
        self.mtda.debug(3, "storage.helpers.image._close()")

        result = True
        if self.handle is not None:
            self.handle.close()
            self.handle = None
            self.bmapDict = None
            if self._attachment is not None:
                if self._attachment.detach() is True:
                    self._attachment = None
                else:
                    result = False
            if self._rollback and hasattr(self, 'rollback'):
                self.rollback(ignore_missing=True)
            self._rollback = False
            try:
                subprocess.check_output(["sync"])
            except subprocess.CalledProcessError:
                result = False

        self.mtda.debug(3, f"storage.helpers.image._close(): {str(result)}")
        return result

    def close(self):
        self.mtda.debug(3, "storage.helpers.image.close()")

        with self.lock:
            result = self._close()

        self.mtda.debug(3, f"storage.helpers.image.close(): {str(result)}")
        return result

    def _medium(self):
        return Medium(self.file)

    def _write_medium(self):
        """Medium images are written to (the medium by default)."""
        return self._medium()

    def open(self):
        self.mtda.debug(3, "storage.helpers.image.open()")
        with self.lock:
            result = True
            if self._status() == CONSTS.STORAGE.ON_HOST:
                if self.handle is None:
                    result = self._open()
        self.mtda.debug(3, f"storage.helpers.image.open(): {str(result)}")
        return result

    def _open(self):
        """Open the medium for an image to be written: raw media are
        written directly, others (qcow2) through a NBD device of the agent
        so their format is preserved."""
        medium = self._write_medium()
        path = medium.path
        if medium.format != 'raw':
            self._attachment = NbdAttachment(medium, readonly=False)
            path = self._attachment.attach()
        self.mtda.debug(2, "storage.helpers.image._open(): "
                           f"writing {medium} through {path}")
        try:
            self.handle = open(path, "r+b")
        except OSError:
            if self._attachment is not None:
                self._attachment.detach()
                self._attachment = None
            raise
        self.handle.seek(0, 0)
        self._rollback = True
        return True

    def status(self):
        self.mtda.debug(3, "storage.helpers.image.status()")
        with self.lock:
            result = self._status()

        self.mtda.debug(3, f"storage.helpers.image.status(): {str(result)}")
        return result

    def _get_hasher_by_name(self):
        algo = self.bmapDict["ChecksumType"]
        if algo == 'sha256':
            return hashlib.sha256()
        elif algo == 'md5':
            return hashlib.md5()
        else:
            self.mtda.debug(1, "storage.helpers.image._get_hasher_by_name(): "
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
        self.mtda.debug(3, "storage.helpers.image.write()")

        with self.lock:
            result = None
            if self.handle is not None:
                # Check if there is a valid bmapDict, write all data otherwise
                if self.bmapDict is not None:
                    result = self._write_with_bmap(data)
                else:
                    # No bmap
                    result = self.handle.write(data)
                    self.mtda.notify_write(size=len(data), name=self.name)

        self.mtda.debug(3, f"storage.helpers.image.write(): {str(result)}")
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
                self.mtda.notify_write(size=nbytes, mapped=self.mappedBytes,
                                       name=self.name)
            else:
                # the range already got incremented, hence we need to iterate
                # until the begin of the current range
                nbytes = min(remaining,
                             (cur_range["first"] - writtenBlocks)
                             * blksize - self.overlap)
                self.handle.seek(nbytes, io.SEEK_CUR)
                self.mtda.notify_write(seek=nbytes, mapped=self.mappedBytes,
                                       name=self.name)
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
        self.mtda.debug(2, "storage.helpers.image._validate_and_reset_range(): "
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
        result = self.handle.write(data)
        return result
