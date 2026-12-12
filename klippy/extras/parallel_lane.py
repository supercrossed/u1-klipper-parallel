# [parallel_lane NAME] config sections (see parallel_lanes.py)
#
# Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from . import parallel_lanes

def load_config_prefix(config):
    mgr = config.get_printer().load_object(config, 'parallel_lanes')
    return parallel_lanes.ParallelLane(config, mgr)
