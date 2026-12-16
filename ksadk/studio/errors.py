"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import errors

sys.modules[__name__] = errors
