"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import pagination

sys.modules[__name__] = pagination
