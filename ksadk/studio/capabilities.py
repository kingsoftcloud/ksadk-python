"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import capabilities

sys.modules[__name__] = capabilities
