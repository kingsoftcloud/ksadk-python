"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import resource_connections

sys.modules[__name__] = resource_connections
