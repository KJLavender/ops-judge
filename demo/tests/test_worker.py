"""Simulates a test that looks like a timing problem but fails on every attempt."""


def wait_until_ready(timeout: float) -> float:
    """Seconds the worker took to start."""
    return 5.2


def test_worker_starts_in_time():
    took = wait_until_ready(timeout=5.0)
    assert took < 5.0, f"worker was not ready in time ({took}s)"
