"""Check a dispatch before anything is created for it.

Pure functions: no filesystem, no network, no side effects. That is not
tidiness -- it means every rejection rule can be tested with a dictionary, and
it means the rules live in one readable file instead of scattered through the
code that acts on them.

The reason this exists at all is that `key` and every `files` name become path
components (S69, S56), and player code is user-submitted. A `files` key of
`../../etc/cron.d/x` is the obvious thing not to allow; the less obvious one is
a key containing a newline, which is harmless as a path but splits a log line
in two.

Rejections are values, not exceptions raised from deep inside parsing: the
caller wants to report which rule failed, and a message is more useful than a
bare ValueError.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import config

_KEY_RE = re.compile(config.IDENT_RE)
_NAME_RE = re.compile(config.PLAYER_NAME_RE)


@dataclass(frozen=True)
class Task:
    """A validated dispatch, ready to act on.

    Only produced by `validate`, so holding one means every field has been
    checked. The raw dict does not leave this module.
    """
    key: str
    evaluation_id: str
    files: dict[str, str]
    entry: str
    wall_ms: int
    mem_mb: int
    max_players: int


class InvalidTask(Exception):
    """The dispatch cannot be run. `detail` says which rule failed."""

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


def validate(raw: object) -> Task:
    """Turn a raw `/work` response into a `Task`, or raise `InvalidTask`.

    Order matters only for the error message: the first thing wrong is the
    most useful thing to report, and fixing it usually reveals whether the
    rest were real.
    """
    if not isinstance(raw, dict):
        raise InvalidTask(f"dispatch is not an object but {type(raw).__name__}")

    key = _ident(raw, "key")
    evaluation_id = _ident(raw, "evaluationId")

    files = _files(raw.get("files"))
    entry = _entry(raw.get("entry"), files)

    kill = raw.get("killLimits")
    if not isinstance(kill, dict):
        raise InvalidTask("killLimits is missing or not an object")
    wall_ms = _positive_int(kill, "wallMs", "killLimits.wallMs")
    mem_mb = _positive_int(kill, "memMb", "killLimits.memMb")

    max_players = _positive_int(raw, "maxPlayers", "maxPlayers")

    return Task(
        key=key,
        evaluation_id=evaluation_id,
        files=files,
        entry=entry,
        wall_ms=wall_ms,
        mem_mb=mem_mb,
        max_players=max_players,
    )


def _ident(raw: dict, field: str) -> str:
    """`key` and `evaluationId` both go into paths and cgroup names.

    `evaluationId` is only a label now (S69) -- but it is a label that lands in
    log lines, and a value with a newline in it would forge log entries.
    """
    value = raw.get(field)
    if not isinstance(value, str) or not value:
        raise InvalidTask(f"{field} is missing or not a string")
    if not _KEY_RE.match(value):
        raise InvalidTask(
            f"{field} {value!r} must match {config.IDENT_RE} -- it becomes a path "
            f"and a cgroup name")
    return value


def _files(obj: object) -> dict[str, str]:
    """Every name is a path component; every value is judge/player source."""
    if not isinstance(obj, dict) or not obj:
        raise InvalidTask("files is missing, empty, or not an object")

    total = 0
    out: dict[str, str] = {}
    for name, content in obj.items():
        _check_filename(name)
        if not isinstance(content, str):
            raise InvalidTask(
                f"files[{name!r}] is {type(content).__name__}, not a string")
        out[name] = content
        # JSON escapes, so the wire size can be larger than the content. The
        # cap is on what we hold, which is what can exhaust this process.
        total += len(content.encode())
        total += len(name.encode())
        if total > config.MAX_FILES_BYTES:
            raise InvalidTask(
                f"files exceed {config.MAX_FILES_BYTES} bytes "
                f"(S49: the cap is on the whole package)")

    return out


def _check_filename(name: object) -> None:
    if not isinstance(name, str) or not name:
        raise InvalidTask("files contains a non-string or empty name")
    if len(name.encode()) > config.MAX_FILENAME_BYTES:
        raise InvalidTask(f"file name too long: {name[:40]!r}...")

    # A path component, not a path. Anything that could climb out of the
    # evaluation directory is refused as a name rather than sanitised.
    if name in (".", ".."):
        raise InvalidTask(f"file name {name!r} is a directory reference")
    for bad in ("/", "\\", "\0", "\n", "\r"):
        if bad in name:
            raise InvalidTask(
                f"file name {name!r} contains {bad!r}; names are flat")


def _entry(obj: object, files: dict[str, str]) -> str:
    """The executable the sandbox will run.

    It must be one of the files: the sandbox chmods that file and execs it, so
    an entry naming something absent would fail as a mysterious judge crash
    instead of a clear rejection.
    """
    if not isinstance(obj, str) or not obj:
        raise InvalidTask("entry is missing or not a string")
    if obj not in files:
        raise InvalidTask(
            f"entry {obj!r} is not among files ({', '.join(sorted(files)[:5])}"
            f"{'...' if len(files) > 5 else ''})")
    return obj


def _positive_int(raw: dict, field: str, label: str) -> int:
    value = raw.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidTask(f"{label} is missing or not an integer (got {value!r})")
    if value <= 0:
        raise InvalidTask(f"{label} must be positive, got {value}")
    return value


# --- spawn-time checks -----------------------------------------------------
#
# These run during an evaluation rather than at dispatch. They live here
# because they are the same kind of rule: a shape somebody else chose.


def player_name_ok(name: object) -> bool:
    """Whether a judge-chosen player name is usable.

    The name appears in log prefixes and in error messages, so it is checked
    the same way a filename is -- it is a string from outside this module.
    """
    return isinstance(name, str) and bool(_NAME_RE.match(name))
