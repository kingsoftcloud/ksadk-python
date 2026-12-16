"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import model_wire_failure

sys.modules[__name__] = model_wire_failure
