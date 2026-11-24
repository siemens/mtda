# ---------------------------------------------------------------------------
# Video interface for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import abc

from mtda.subsystem import Subsystem


class VideoController(Subsystem, kind='video'):

    @property
    def format(self):
        return None

    @abc.abstractmethod
    def start(self):
        """ Start video capture """
        return False

    @abc.abstractmethod
    def stop(self):
        """ Stop video capture """
        return False

    def activate(self):
        self.start()

    def deactivate(self):
        self.stop()

    @abc.abstractmethod
    def url(self, host="", opts=None):
        """ URL for the video stream """
        return None

    def snapshot(self):
        """Capture a single frame from the video stream.

        Returns:
            tuple: (data: bytes, content_type: str) where data is the raw
                   image bytes (e.g. JPEG) and content_type is the MIME type
                   (e.g. "image/jpeg").  Returns (None, None) if capture is
                   not available or fails.
        """
        return (None, None)

    def frames(self):
        """Frames of the video (an object whose get(previous, timeout)
        returns the JPEG data of a frame other than previous and close()
        stops reading them)."""
        raise NotImplementedError(f'{self.driver} video cannot be '
                                  'streamed')

    def connect(self, session=None, input=None):
        """Open a RFB (VNC) connection to the video for session: returns
        a connected socket the RFB traffic of a client is relayed through
        (see VideoService.tunnel()). The key and pointer events of the
        client are sent to input (an InputSink: press() and move(), None
        drops them) unless the RFB server of the video handles them
        itself."""
        raise NotImplementedError(f'{self.driver} video cannot be '
                                  'tunneled')
