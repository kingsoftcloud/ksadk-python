"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import skill_discovery

sys.modules[__name__] = skill_discovery
