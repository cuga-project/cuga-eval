import sys
from pathlib import Path

# The adapter modules import each other as the `cuga_tau3` package (both the tau2-side runner
# and the CUGA worker put benchmarks/tau3 on sys.path); do the same for the tests.
TAU3_DIR = Path(__file__).resolve().parents[1]
if str(TAU3_DIR) not in sys.path:
    sys.path.insert(0, str(TAU3_DIR))
