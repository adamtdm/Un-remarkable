"""Coordinate task work and ownership changes across the web and stdio processes."""

import contextlib
import fcntl
from collections.abc import Iterator

from rmcompanion.store.db import Database


@contextlib.contextmanager
def task_role_lock(db: Database, *, exclusive: bool = False) -> Iterator[None]:
    with db.db_path.with_suffix(".task-lock").open("a") as lock:
        mode = (fcntl.LOCK_EX | fcntl.LOCK_NB) if exclusive else fcntl.LOCK_SH
        fcntl.flock(lock, mode)
        yield
