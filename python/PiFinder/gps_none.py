#!/usr/bin/python
# -*- coding:utf-8 -*-
"""
GPS stand-in for builds with no GPS receiver (StarNudge).

Location and time arrive over the same ``gps_queue`` from the web
interface instead (the phone supplies the time; the location is a saved
site), so this process has nothing to do. It exists only so the rest of
PiFinder's startup, which always spawns a GPS process, is unchanged.
"""

import logging
import time

from PiFinder.multiproclogging import MultiprocLogging

logger = logging.getLogger("GPS.None")


def gps_monitor(gps_queue, console_queue, log_queue):
    MultiprocLogging.configurer(log_queue)
    logger.info("No GPS hardware configured; location and time come from the web")
    while True:
        time.sleep(60)
