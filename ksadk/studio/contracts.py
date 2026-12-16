"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import contracts

sys.modules[__name__] = contracts
