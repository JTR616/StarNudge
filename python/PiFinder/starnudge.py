#!/usr/bin/python
# -*- coding:utf-8 -*-
"""
StarNudge build profile.

StarNudge is a screenless, keypad-less, GPS-less plate-solving finder built
on PiFinder's software (https://github.com/brickbots/PiFinder, GPL-3.0).
This module holds the few helpers that make PiFinder behave as a StarNudge;
everything is driven by options in ``default_config.json`` so a stock
PiFinder config keeps stock behaviour.
"""

from typing import Any, FrozenSet

PRODUCT_NAME = "StarNudge"

# Where a StarNudge gets its software from (the fork of PiFinder).
UPDATE_REPO = "JTR616/StarNudge"
UPDATE_BRANCH = "starnudge"
UPDATE_RAW_URL = f"https://raw.githubusercontent.com/{UPDATE_REPO}/{UPDATE_BRANCH}"


def excluded_catalogs(cfg: Any = None) -> FrozenSet[str]:
    """Catalog codes that are never loaded into memory.

    The WDS double-star catalog alone is ~131k of PiFinder's ~152k catalog
    entries and most of the main process's memory; leaving it out is what
    lets StarNudge run on a 1 GB Raspberry Pi.
    """
    if cfg is None:
        from PiFinder import config

        cfg = config.Config()
    codes = cfg.get_option("excluded_catalogs", []) or []
    return frozenset(str(code) for code in codes)
