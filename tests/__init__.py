import logging
import os
from pathlib import Path

# Disable most logging for unit tests.
logging.disable(logging.CRITICAL)

# Set globals.
REPODIR = Path(__file__).parents[1]
TESTSDIR = REPODIR / 'tests'
TESTDATADIR = TESTSDIR / 'data'


def tree_size(path) -> int:
    """Sizes of everything under path, directories included.

    Directory sizes depend on the filesystem (4096 on ext4, less on btrfs), so ask for them.
    """
    return sum(
        os.path.getsize(root) + sum(os.path.getsize(os.path.join(root, name)) for name in files)
        for root, _, files in os.walk(path)
    )
