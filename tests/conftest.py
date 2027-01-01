"""Fixtures that more than one test file uses."""

import signal

import pytest


@pytest.fixture
def bounded_time():
    """Fail a test that never ends. A mutant that loops can fill the CI runner's memory."""

    def expired(signum, frame):
        # Not an Exception, so the code's own error handling can't catch it.
        pytest.fail("The test ran for 5 seconds: the code under test is looping.")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(5)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)
