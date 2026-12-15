"""Hard deadline for each PostgreSQL test, including teardown after a failure."""
import faulthandler
import os
import sys

import pytest

# Leave the 240s million-row plan test time to report a normal timeout.
WATCHDOG_SECONDS = 270


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item):
    # Capture replaces stderr during each phase. Keep the original descriptor
    # open so a hard exit cannot discard the traceback with the captured logs.
    with os.fdopen(os.dup(sys.stderr.fileno()), 'w') as output:
        faulthandler.dump_traceback_later(WATCHDOG_SECONDS, file=output, exit=True)
        try:
            return (yield)
        finally:
            faulthandler.cancel_dump_traceback_later()
