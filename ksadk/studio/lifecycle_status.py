"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import lifecycle_status

sys.modules[__name__] = lifecycle_status
