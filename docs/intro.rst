Introduction
============

Multi-Tenant Device Access (or MTDA for short) is a relatively small Python application
acting as an interface to a test device. It provides mechanisms to remotely turn the
device on or off (assuming an IP/USB power switch is available), write images to
storages shared between the host and the device and swap them between both (also
requiring special hardware) or simply access its console (in most cases serial).
