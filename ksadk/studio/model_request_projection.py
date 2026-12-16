"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import model_request_projection

sys.modules[__name__] = model_request_projection
