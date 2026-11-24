# ---------------------------------------------------------------------------
# QEMU video capture for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import socket

# Local imports
from mtda.support.qmp import QmpClient
from mtda.video.controller import VideoController


class QemuVideoController(VideoController, driver='qemu'):

    machine = 'qemu'

    def __init__(self, ctx, config=None, role=None):
        super().__init__(ctx, config, role)
        self.sink = "xvimagesink"
        self.qmp = None
        self.vnc = 5900

    def configure(self, conf):
        self.ctx.debug(3, "video.qemu.configure()")

        result = True
        if 'sink' in conf:
            self.sink = conf['sink']
        if 'vnc' in conf:
            self.vnc = int(conf['vnc'])
        self.qmp = QmpClient.from_config(conf, self.ctx.debug)

        self.ctx.debug(3, f"video.qemu.configure(): {str(result)}")
        return result

    @property
    def format(self):
        return "VNC"

    def probe(self):
        self.ctx.debug(3, "video.qemu.probe()")
        return True

    def start(self):
        return True

    def stop(self):
        return True

    def deactivate(self):
        super().deactivate()
        self.qmp.close()

    def connect(self, session=None, input=None):
        self.ctx.debug(3, "video.qemu.connect()")

        # input is not used: the VNC server of qemu sends the input of
        # the client to the target itself (sessions locked out of the
        # target are kept out by the gate and by the release of their
        # tunnels when the target is locked)

        # the VNC server of qemu only listens on the loopback interface
        sock = socket.create_connection(('127.0.0.1', self.vnc), timeout=5)
        sock.settimeout(None)
        return sock

    def snapshot(self):
        self.ctx.debug(3, "video.qemu.snapshot()")

        import io
        import tempfile
        from PIL import Image

        try:
            with tempfile.NamedTemporaryFile(suffix=".ppm") as tmp:
                self.qmp.execute("screendump", {"filename": tmp.name})
                tmp.seek(0)
                img = Image.open(tmp.name)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=85)
                return (buf.getvalue(), "image/jpeg")
        except Exception as e:
            self.ctx.debug(1, f"video.qemu.snapshot(): {e}")
            return (None, None)

    def url(self, host="", opts=None):
        self.ctx.debug(3, f"video.qemu.url(host={host}, opts={opts}")

        if host is None or host == "":
            host = socket.getfqdn()
            self.ctx.debug(3, f"video.qemu.url: using host='{str(host)}'")
        result = f'gst-pipeline: rfbsrc host={host} port={self.vnc} ! {self.sink}'
        if opts is not None:
            if 'sink' in opts:
                if 'name' in opts['sink']:
                    result += f" name=\"{opts['sink']['name']}\""

        self.ctx.debug(3, f"video.qemu.url(): {str(result)}")
        return result
