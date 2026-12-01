"""Compatibility alias for the shared Qt-free output privacy implementation.

Both import paths intentionally resolve to one module, including private state,
registered secrets, classes and monkeypatched policy constants.
"""

import sys

from toolbox import output_privacy as _implementation

sys.modules[__name__] = _implementation
