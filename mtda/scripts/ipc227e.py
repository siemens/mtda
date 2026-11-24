# ---------------------------------------------------------------------------
# MTDA Scripts for IPC227E
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import time


def ipc227e_enter_bios():
    # system may take a while to come up if SecureBoot settings were reset
    # send a storm of esc key presses for 50 seconds to make sure it enters
    # the BIOS.
    for i in range(5):
        start = time.time()
        while (time.time() - start) < 10:
            mtda.keyboard_press('<esc>', repeat=5)
        sleep(0.1)


def ipc227e_enter_secure_boot_option():
    mtda.keyboard_press('<right>')
    mtda.keyboard_press('<down>')
    mtda.keyboard_press('<enter>')
    sleep(10)


def ipc227e_disable_secure_boot():
    mtda.keyboard_press('<down>', repeat=3)
    mtda.keyboard_press('<up>', repeat=2)
    mtda.keyboard_press('<enter>')
    mtda.keyboard_press('<up>')
    sleep(1)
    mtda.keyboard_press('<enter>')


def ipc227e_enable_secure_boot():
    mtda.keyboard_press('<down>', repeat=3)
    mtda.keyboard_press('<up>', repeat=2)
    mtda.keyboard_press('<enter>')
    mtda.keyboard_press('<down>')
    sleep(1)
    mtda.keyboard_press('<enter>')


def ipc227e_erase_secure_boot_settings():
    mtda.keyboard_press('<down>', repeat=3)
    mtda.keyboard_press('<up>')
    mtda.keyboard_press('<enter>')
    mtda.keyboard_press('<down>')
    sleep(1)
    mtda.keyboard_press('<enter>')


def ipc227e_restore_secure_boot_factory_settings():
    mtda.keyboard_press('<down>', repeat=3)
    mtda.keyboard_press('<enter>')
    mtda.keyboard_press('<down>')
    sleep(1)
    mtda.keyboard_press('<enter>')


def ipc227e_apply_secure_boot_settings():
    mtda.keyboard_press('<f10>')
    sleep(1)
    mtda.keyboard_press('<enter>')
    sleep(5)


def ipc227e_reset_tpm():
    ipc227e_enter_bios()
    ipc227e_enter_secure_boot_option()
    ipc227e_disable_secure_boot()
    ipc227e_erase_secure_boot_settings()
    ipc227e_apply_secure_boot_settings()
    return 0


def ipc227e_reset_tpm_factory():
    ipc227e_enter_bios()
    ipc227e_enter_secure_boot_option()
    ipc227e_disable_secure_boot()
    ipc227e_restore_secure_boot_factory_settings()
    ipc227e_apply_secure_boot_settings()
    return 0


def ipc227e_enable_secureboot():
    ipc227e_enter_bios()
    ipc227e_enter_secure_boot_option()
    ipc227e_enable_secure_boot()
    ipc227e_apply_secure_boot_settings()
    return 0


def ipc227e_disable_secureboot():
    ipc227e_enter_bios()
    ipc227e_enter_secure_boot_option()
    ipc227e_disable_secure_boot()
    ipc227e_apply_secure_boot_settings()
    return 0


def ipc227e_boot_from_usb():
    ipc227e_enter_bios()
    mtda.keyboard_press('<right>')
    mtda.keyboard_press('<enter>')
    sleep(0.5)
    mtda.keyboard_press('<down>', repeat=10)
    mtda.keyboard_press('<enter>')
    return 0


def ipc227e_power_on():
    scripts.check_reset_tpm() or \
        scripts.check_reset_tpm_factory() or \
        scripts.check_disable_secureboot() or \
        scripts.check_enable_secureboot() or \
        scripts.check_boot_from_usb()
