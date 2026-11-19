# ---------------------------------------------------------------------------
# This Isar layer is part of MTDA
# Copyright (C) 2026 Siemens AG
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

inherit image

DESCRIPTION = "Debian image for MTDA assist boards"

SBOM_DISTRO_SUPPLIER = "mtda-users <mtda-users@googlegroups.com>"
SBOM_DISTRO_NAME = "MTDA-Debian-GNU-Linux"
SBOM_DISTRO_SUMMARY = "${DESCRIPTION}"

LICENSE = "MIT"
LIC_FILES_CHKSUM = "file://${LAYERDIR_core}/licenses/COPYING.MIT;md5=838c366f69b72c5df05c96dff79b35f2"

PV = "1.0"

ISAR_RELEASE_CMD = "git -C ${LAYERDIR_mtda} describe --always --tags --dirty --match 'v[0-9].[0-9]*'"

# We suffix u-boot-script with DISTRO and MACHINE, remove the non-suffixed
# version of the package
IMAGE_INSTALL:remove = "u-boot-script"

# Custom u-boot script for the beaglebone-black
IMAGE_INSTALL:append:beaglebone-black = " u-boot-script-${DISTRO}-${MACHINE}"

# Custom u-boot script for the nanopi-neo
IMAGE_INSTALL:append:nanopi-neo = " u-boot-script-${DISTRO}-${MACHINE}"

IMAGE_INSTALL += "                       \
    mtda                                 \
    mtda-www                             \
    mtda-hostname                        \
    mtda-network                         \
    mtda-repo                            \
    local-settings                       \
    sshd-regen-keys                      \
"

IMAGE_PREINSTALL += "                    \
    iproute2                             \
    isc-dhcp-client                      \
    mjpg-streamer                        \
    ustreamer                            \
    pdudaemon-client                     \
    sd-mux-ctrl                          \
    ssh                                  \
    sudo                                 \
    systemd-timesyncd                    \
    usbsdmux                             \
    vim                                  \
    wireless-regdb                       \
    wireless-tools                       \
    bluetooth                            \
    python3-libgpiod                     \
    gpiod                                \
"

IMAGE_PREINSTALL:remove:ubuntu-noble = "pdudaemon-client"

# HomeKit support
IMAGE_INSTALL += "python3-hap-python"

# LAVA support
IMAGE_PREINSTALL:append:lava = " lava-dispatcher"

# Expand root file-system
IMAGE_INSTALL:append = " expand-on-first-boot "

# Having zstd enables initrd compression with zstd
# which leads to much faster decompression times on slow hardware
IMAGE_PREINSTALL:append = " zstd"

# Create a "mtda" user account with "mtda" as the default password
# For ab-rootfs update, we assign a stable uid/gid
GROUPS += "mtda"
GROUP_mtda[gid] = "1001"

USERS += "mtda"
USER_mtda[uid] = "1001"
USER_mtda[gid] = "mtda"
USER_mtda[home] = "/var/lib/mtda"
USER_mtda[comment] = "Multi-Tenant Device Access"
USER_mtda[flags] = "system create-home clear-text-password"
USER_mtda[groups] = "mtda sudo"
USER_mtda[password] ??= "mtda"
USER_mtda[shell] = "/bin/bash"

# Precompile Python modules to avoid slow in-memory compilation on startup
ROOTFS_FEATURES:remove = "clean-pycache"
ROOTFS_POSTPROCESS_COMMAND += "image_compile_pycache"
image_compile_pycache() {
    sudo -E chroot '${ROOTFSDIR}' sh -c 'python3 -m compileall -q /usr/lib/python3*'
}
