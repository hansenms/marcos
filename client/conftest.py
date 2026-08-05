# Temporary shim so tests can import the ``marcos_client`` package before it
# has a real pyproject.toml / editable install. Remove once packaging lands.
import sys
from pathlib import Path

_SRC = Path(__file__).parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
