"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import repository

sys.modules[__name__] = repository
