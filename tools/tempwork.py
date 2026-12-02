"""Throwaway work folders under the temp folder, removed at the end, also on a failure.

    import tempwork
    work = tempwork.make("p6_bench_")      # removed at interpreter exit: normal end, sys.exit or uncaught error
    ...
    tempwork.remove(work)                  # or earlier, once the work on it is done

    with tempwork.work_dir("p6_x_") as work:   # removed when the block ends
        ...

On Windows a file that is still open cannot be deleted, and `shutil.rmtree(..., ignore_errors=True)` then keeps it
without a word: a database copy held by a SQLite connection stayed behind in the temp folder after every bench run.
`remove` closes the SQLite connections and the logging file handlers still open first, retries, and warns on stderr
when the folder is still there. Call it only once the work on the folder is over. Only the folder given is removed.
"""

from __future__ import annotations

import atexit
import contextlib
import gc
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Iterator


def _close_open_files(path: str) -> None:
    """Close what keeps files of `path` open: SQLite connections and logging file handlers under it.

    A connection does not tell which file it opened, so every connection still alive in this process is closed:
    `remove` runs when the work is over. Closing twice is harmless."""
    gc.collect()  # unreferenced connections close here
    for obj in gc.get_objects():
        if isinstance(obj, sqlite3.Connection):
            with contextlib.suppress(Exception):
                obj.close()
    root = os.path.normcase(os.path.abspath(path))
    loggers = [logging.getLogger()] + [lg for lg in logging.Logger.manager.loggerDict.values()
                                       if isinstance(lg, logging.Logger)]
    for lg in loggers:
        for h in list(lg.handlers):
            name = getattr(h, "baseFilename", "")
            if name and os.path.normcase(os.path.abspath(name)).startswith(root):
                lg.removeHandler(h)
                with contextlib.suppress(Exception):
                    h.close()


def remove(path: str, tries: int = 10) -> bool:
    """Delete the work folder `path`; True when it is gone. Warns on stderr when a file in it stays open."""
    for _ in range(tries):
        if not os.path.exists(path):
            return True
        _close_open_files(path)
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return True
        time.sleep(0.5)
    print(f"warning: could not remove the work folder {path} (a file in it is still open)", file=sys.stderr)
    return False


def make(prefix: str, keep: bool = False) -> str:
    """A new folder of the temp folder named `prefix`..., removed at interpreter exit unless `keep`."""
    path = tempfile.mkdtemp(prefix=prefix)
    if not keep:
        atexit.register(remove, path)
    return path


@contextlib.contextmanager
def work_dir(prefix: str) -> Iterator[str]:
    """`with work_dir("p6_x_") as work:` a folder of the temp folder removed when the block ends, also on an error."""
    path = make(prefix)
    try:
        yield path
    finally:
        remove(path)
