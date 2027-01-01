"""CI: the whole suite where everything it needs is installed; a skipped test is a failure.

The plain run (`python -m unittest discover -s tests`) has no PyMax, aiohttp or ffmpeg and skips the tests that
need them. This one runs with the Python of the sidecar venv that `setup_check.py` built, on a machine with
ffmpeg, so those tests run against the pinned versions, and one that stops running is noticed.

Usage: <sidecar venv>/bin/python .github/scripts/full_tests.py
Linux and macOS only: on Windows the POSIX tests are skipped, so this lists them and fails.
"""
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parents[2] / "tests"
# The only skip that is right here, by the start of its reason: it depends on the Python version.
ALLOWED = ("tracemalloc of 3.11 ",)


def main() -> int:
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover(str(TESTS)))
    skipped = [(test.id(), reason) for test, reason in result.skipped if not reason.startswith(ALLOWED)]
    for name, reason in skipped:
        print(f"FAIL: skipped {name}: {reason}")
    if not result.testsRun:
        print("FAIL: no tests were found")
    return 0 if result.testsRun and result.wasSuccessful() and not skipped else 1


if __name__ == "__main__":
    sys.exit(main())
