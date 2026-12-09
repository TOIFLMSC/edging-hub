"""Interlock between accepting a game and stopping the deployed service."""

from contextlib import contextmanager

from fastapi import HTTPException


@contextmanager
def game_start(profile, managed):
    if not managed:
        yield
        return

    import fcntl

    with (profile / '.game-start.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise HTTPException(503, 'Edging Hub обновляется. Повторите запуск через минуту.') from error
        yield
