"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import python_tool_inspection

sys.modules[__name__] = python_tool_inspection
