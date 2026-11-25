# ---------------------------------------------------------------------------
# ustreamer driver for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2024 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import os
import threading
import signal
import subprocess

# Local imports
from mtda import commands
from mtda.video.controller import VideoController
from mtda.video.vnc import MjpegStreamFrames, open_rfb_socket, \
    parse_resolution


class UStreamerVideoController(VideoController, driver='ustreamer'):

    def __init__(self, ctx, config=None, role=None):
        super().__init__(ctx, config, role)
        self.dev = "/dev/video0"
        self.executable = "ustreamer"
        self.lock = threading.Lock()
        self.worker = None
        self.ustreamer = None
        self.port = 8080
        self.desired_fps = 30
        self.resolution = "1280x780"
        self.www = None

    def configure(self, conf):
        self.ctx.debug(3, "video.ustreamer.configure()")

        if 'device' in conf:
            self.dev = conf['device']
            self.ctx.debug(4, 'video.ustreamer.'
                              f'configure(): will use {str(self.dev)}')
        if 'executable' in conf:
            self.executable = conf['executable']
        if 'port' in conf:
            self.port = conf['port']
        if 'resolution' in conf:
            self.resolution = conf['resolution']
        if 'www' in conf:
            self.www = conf['www']

    def devices(self):
        return [self.dev]

    @property
    def format(self):
        return "MJPG"

    def probe(self):
        self.ctx.debug(3, 'video.ustreamer.probe()')

        if self.executable is None:
            raise ValueError('ustreamer executable not specified!')

        if not os.path.exists(self.dev):
            self.ctx.debug(1, f'video.ustreamer.probe(): {self.dev} '
                              'not found!')
            return False

        result = True
        try:
            commands.check_call([self.executable, '--version'])
        except subprocess.SubprocessError as e:
            self.ctx.debug(1, 'error calling %s: %s', self.executable, str(e))
            result = False

        self.ctx.debug(3, f'video.ustreamer.probe(): {str(result)}')
        return result

    def start(self):
        self.ctx.debug(3, 'video.ustreamer.start()')

        options = [
            '-d', self.dev, '-r', self.resolution,
            # only reached through the video tunnels of the agent
            '-s', '127.0.0.1',
            '-p', str(self.port),
            '--drop-same-frames', '30',
            '-c', 'HW',    # do not transcode frames (if supported)
            '-f', str(self.desired_fps),
            '--slowdown',  # capture with 1 fps when no client
            ]
        if self.www:
            options += ['--static', self.www]

        with self.lock:
            self.ustreamer = commands.Popen([self.executable] + options)

        return True

    def stop(self):
        self.ctx.debug(3, 'video.ustreamer.stop()')

        with self.lock:
            if self.ustreamer.poll() is None:
                self.ustreamer.send_signal(signal.SIGINT)
            try:
                self.ustreamer.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.ctx.debug(2, 'video.ustreamer.stop: '
                                  'process did not finish, killing')
                self.ustreamer.kill()

        return True

    def snapshot(self):
        self.ctx.debug(3, "video.ustreamer.snapshot()")

        import urllib.request
        url = f"http://127.0.0.1:{self.port}/snapshot"
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                data = resp.read()
                return (data, "image/jpeg")
        except Exception as e:
            self.ctx.debug(1, f"video.ustreamer.snapshot(): {e}")
            return (None, None)

    def frames(self):
        return MjpegStreamFrames(f"http://127.0.0.1:{self.port}/stream",
                                 self.ctx.debug)

    def connect(self, session=None, input=None):
        self.ctx.debug(3, "video.ustreamer.connect()")

        return open_rfb_socket(input, session, self.frames(),
                               parse_resolution(self.resolution),
                               debug=self.ctx.debug)

    def url(self, host="", opts=None):
        """URL of the stream on the agent (ustreamer only listens on the
        loopback interface: clients use the video tunnel)."""
        self.ctx.debug(3, f"video.ustreamer.url(host='{str(host)}')")

        result = f"http://127.0.0.1:{self.port}/?action=stream"

        self.ctx.debug(3, f'video.ustreamer.url(): {str(result)}')
        return result
