"""Test configuration.

Adds the ``src/`` layout to ``sys.path`` so the test suite runs without an
editable install (``pip install -e .``). When the package *is* installed, this
is harmless.
"""

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
