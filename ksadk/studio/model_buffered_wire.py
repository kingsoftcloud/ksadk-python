"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import model_buffered_wire

sys.modules[__name__] = model_buffered_wire
