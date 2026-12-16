"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import native_background_connection

sys.modules[__name__] = native_background_connection
