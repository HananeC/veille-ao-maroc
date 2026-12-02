import sys
from pathlib import Path

# Les modules de collect/ s'importent « à plat », comme dans la Cloud Function.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
