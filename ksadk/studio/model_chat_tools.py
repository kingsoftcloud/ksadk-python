"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import model_chat_tools

sys.modules[__name__] = model_chat_tools
