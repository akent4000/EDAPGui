"""Run the public offline regression suite without importing the live GUI."""
import logging
import re
import sys
import types
import unittest
from pathlib import Path

def main():
    root = Path(__file__).resolve().parent
    if Path.cwd() != root:
        raise SystemExit("Run from the repository root.")
    stub = types.ModuleType("EDlogger")
    stub.logger = logging.getLogger("offline_regression")
    stub.logger.addHandler(logging.NullHandler())
    stub.logger.propagate = False
    stub.logging = logging
    sys.modules["EDlogger"] = stub
    names = sorted(p.stem for p in root.iterdir()
                   if re.fullmatch(r"test_[a-z0-9_]+\.py", p.name))
    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    return 0 if result.wasSuccessful() else 1

if __name__ == "__main__":
    raise SystemExit(main())
