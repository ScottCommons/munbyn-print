import sys
from pathlib import Path

LINUX = Path(__file__).resolve().parents[1]
for p in (LINUX, LINUX / "vendor", LINUX.parent):  # linux/, its deps, the repo root (munbyn/)
    sys.path.insert(0, str(p))
