"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import model_responses_content

sys.modules[__name__] = model_responses_content
