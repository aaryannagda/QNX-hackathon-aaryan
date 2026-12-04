import sys
from pathlib import Path

# Let tests import the package from the repo root and the builder from tests/.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
