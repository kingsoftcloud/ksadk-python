"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import native_scope

sys.modules[__name__] = native_scope
