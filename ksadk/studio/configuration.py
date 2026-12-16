"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import configuration

sys.modules[__name__] = configuration
