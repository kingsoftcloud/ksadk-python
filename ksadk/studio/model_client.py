"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import model_client

sys.modules[__name__] = model_client
