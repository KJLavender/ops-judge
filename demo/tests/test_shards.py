"""Simulates several jobs of one run failing at once. Every shard fails on attempt 1 and passes on a rerun.

The disk shards hit an error that a rule recognizes. The other one fails without saying why.
"""

import errno
import os


FIRST_ATTEMPT = os.environ.get("GITHUB_RUN_ATTEMPT", "1") == "1"
SHARD = os.environ.get("DEMO_SHARD", "") if FIRST_ATTEMPT else ""


def test_write_cache():
    if SHARD.startswith("disk"):
        raise OSError(errno.ENOSPC, "No space left on device")


def test_unclear():
    assert SHARD != "unclear"
