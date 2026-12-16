"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import native_memory_context

sys.modules[__name__] = native_memory_context
