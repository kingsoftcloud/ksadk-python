"""Source compatibility for the retired Studio test harness."""

import sys

from ksadk.project import native_hook_registration

sys.modules[__name__] = native_hook_registration
