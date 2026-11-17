"""The device token: generated once, then a credential.

A real credential, not an identifier (S35). It is generated on first start,
stored 0600, and printed by --show-token so the operator can paste it into the
server's whitelist. Anyone holding it can dispatch work here, so a leak is a
leak.

It does **not** rotate on restart. That is the point of storing it: a token
that changed every boot would have to be re-entered into the server every
time, and "restart the judging host" would stop being a thing you can do
without touching another machine.

The file is not hot-reloaded either. Change it, restart. Predictable beats
clever for something that runs for weeks.
"""

from __future__ import annotations

import os
import secrets

from . import config

#: 32 bytes -> 64 hex characters. Long enough that guessing is not a thing.
TOKEN_BYTES = 32

#: Mode the token file must have. Readable by root only.
TOKEN_MODE = 0o600


class TokenError(Exception):
    """The token file exists but cannot be used."""


def load_or_create(path: str = config.TOKEN_FILE) -> str:
    """Return the device token, creating it on first run.

    Raises TokenError if a file exists but is unusable -- an empty file, an
    unreadable one, or one whose mode is too permissive. Silently regenerating
    in those cases would lock the operator out of their own whitelist with no
    explanation, and a world-readable token is not something to paper over.
    """
    if os.path.exists(path):
        return _load(path)

    token = secrets.token_hex(TOKEN_BYTES)
    _write(path, token)
    return token


def _load(path: str) -> str:
    mode = os.stat(path).st_mode & 0o777
    if mode & 0o077:
        raise TokenError(
            f"{path} is mode {mode:o}; a token readable by group or other is not "
            f"a token. Fix with: chmod 600 {path}")

    try:
        with open(path) as f:
            token = f.read().strip()
    except OSError as e:
        raise TokenError(f"cannot read {path}: {e}") from e

    if not token:
        raise TokenError(
            f"{path} is empty. Delete it to generate a new token, then update "
            f"the server whitelist -- an empty token authenticates nothing.")
    if len(token) < 32:
        raise TokenError(
            f"{path} holds a {len(token)}-character token; expected at least 32. "
            f"It was probably truncated by a bad copy. Delete it to regenerate.")
    return token


def _write(path: str, token: str) -> None:
    """Create the file atomically, with the right mode, or not at all.

    Written to a temporary name first and renamed, so a crash mid-write cannot
    leave an empty token behind -- which _load would then reject, locking the
    operator out on the next boot for no visible reason.
    """
    directory = os.path.dirname(path) or "."
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
    except OSError as e:
        raise TokenError(f"cannot create {directory}: {e}") from e

    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        # O_EXCL so we never adopt a file someone else planted, and the mode is
        # given at creation time: a chmod after open would leave a window where
        # the token is readable by anyone.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, TOKEN_MODE)
        try:
            os.write(fd, (token + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise TokenError(f"cannot write {path}: {e}") from e