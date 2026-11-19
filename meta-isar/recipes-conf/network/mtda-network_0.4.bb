# This Isar layer is part of MTDA
# Copyright (C) 2024-2026 Siemens AG
# SPDX-License-Identifier: MIT

DESCRIPTION = "MTDA network configuration using network-manager"
MAINTAINER = "Cedric Hombourger <chombourger@gmail.com>"
DEBIAN_DEPENDS = "network-manager"
DPKG_ARCH = "all"

SRC_URI = " \
    file://90-systemd-networkd-disabled.preset \
    file://10-carrier-wait.conf \
    file://10-wait-online.conf \
"

inherit dpkg-raw

do_install() {
    # disable systemd-networkd service
    install -d -m 755 ${D}/etc/systemd/system-preset
    install -m 644 ${WORKDIR}/90-systemd-networkd-disabled.preset ${D}/etc/systemd/system-preset/

    # extend carrier wait timeout for ethernet devices so switches have time to boot
    install -d -m 755 ${D}/etc/NetworkManager/conf.d
    install -m 644 ${WORKDIR}/10-carrier-wait.conf ${D}/etc/NetworkManager/conf.d/

    # bump wait-online timeout to match carrier wait
    install -d -m 755 ${D}/etc/systemd/system/NetworkManager-wait-online.service.d
    install -m 644 ${WORKDIR}/10-wait-online.conf ${D}/etc/systemd/system/NetworkManager-wait-online.service.d/
}
