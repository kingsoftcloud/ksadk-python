"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import workspace

sys.modules[__name__] = workspace
