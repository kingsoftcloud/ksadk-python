"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import model_content_stream

sys.modules[__name__] = model_content_stream
