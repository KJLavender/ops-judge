"""Simulates a test that depends on timing: the worker misses its deadline on attempt 1 only."""

import os


def wait_until_ready(timeout: float) -> float:
    """Seconds the worker took to start."""
    return 5.2 if os.environ.get("GITHUB_RUN_ATTEMPT", "1") == "1" else 1.3


def test_worker_starts_in_time():
    took = wait_until_ready(timeout=5.0)
    assert took < 5.0, f"worker was not ready in time ({took}s)"
