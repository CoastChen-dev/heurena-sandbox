"""Check a `/work` payload before anything is created for it.

Pure functions: no filesystem beyond one `stat` for `modelRef`, no network, no
side effects. That is what makes every rejection rule testable with a
dictionary, and it is why the rules live in one readable file instead of
scattered through the code that acts on them.

The shape is `docs/契约-work载荷与judge接口.md` §1.1, and this module is the
whole of the driver's side of it (§1.2's "who validates" column, the 驱动
rows). Three things about that shape are load-bearing and easy to get wrong:

**`judge.files` never contains a player's code** (§1.3 ②). That is Z1's fix:
the old payload merged `{**pack_files, **player_files}` and let the player win
on a name collision, so a submission called `judge.py` would become the judge.
Here a player's code has exactly one entry point -- `players.<side>.source` --
and a name in `judge.files` is a name the pack chose.

**`resources` arrives on each player, not at the top level** (§1.3 ③). The
server names them; the driver copies them into each player's directory. A
player's source is inline because it is small, a model is a path because it is
not (§1.3 ①).

**Every limit is required.** There is no "unlimited" (S78). A player without
`procLimit` can occupy the host's pid table, and `--processes` is the only
thing that stops it, so a missing limit is a refusal rather than a default.

Rejections are values, not exceptions from deep inside parsing: the caller
wants to report which rule failed, and a sentence is more useful than a bare
ValueError.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from . import config, languages

_KEY_RE = re.compile(config.IDENT_RE)
_NAME_RE = re.compile(config.PLAYER_NAME_RE)


@dataclass(frozen=True)
class Player:
    """One side of an evaluation, as the server described it."""

    side: str
    source: str
    language: str

    #: Absolute path to this player's model file, or None. Never the bytes:
    #: a model is up to 64 MiB and JSON is the wrong channel (§1.3 ①).
    model_ref: str | None

    #: File names (not contents) the pack promised this player, from
    #: `meta.json`'s `resources`. The driver copies them from `judge.files`
    #: into the player's directory -- a player imports them, so they have to
    #: sit beside its source, not beside the judge.
    resources: tuple[str, ...] = ()


@dataclass(frozen=True)
class Judge:
    """The trusted program, and the files it needs beside it."""

    entry: str
    files: dict[str, str]


@dataclass(frozen=True)
class Task:
    """A validated dispatch, ready to act on.

    Only produced by `validate`, so holding one means every field has been
    checked. The raw dict does not leave this module.
    """

    key: str
    evaluation_id: str
    judge: Judge
    players: dict[str, Player]
    wall_ms: int
    cpu_ms: int
    player_mem_mb: int
    proc_limit: int
    judge_mem_mb: int
    evaluation_wall_ms: int
    max_players: int

    def resource_files(self) -> dict[str, str]:
        """The pack files every player may see, by name.

        Read from `judge.files`, because that is where the server put them
        (§1.3 ③) -- one copy on the wire, one copy on disk per player. A name
        a pack promised but did not ship is caught in `validate`, so this
        cannot produce a partial map.
        """
        wanted: set[str] = set()
        for player in self.players.values():
            wanted.update(player.resources)
        return {name: self.judge.files[name] for name in wanted}


class InvalidTask(Exception):
    """The dispatch cannot be run. `detail` says which rule failed."""

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


def validate(raw: object) -> Task:
    """Turn a raw `/work` response into a `Task`, or raise `InvalidTask`.

    Order matters only for the error message: the first thing wrong is the
    most useful thing to report, and fixing it usually reveals whether the
    rest were real. The one exception is `key`/`evaluationId` first, because
    every later message is useless if the caller cannot say which task it is
    about.
    """
    if not isinstance(raw, dict):
        raise InvalidTask(f"dispatch is not an object but {type(raw).__name__}")

    key = _ident(raw, "key")
    evaluation_id = _ident(raw, "evaluationId")

    judge = _judge(raw.get("judge"))
    players = _players(raw.get("players"), judge)

    limits = raw.get("limits")
    if not isinstance(limits, dict):
        raise InvalidTask("limits is missing or not an object")
    wall_ms = _positive_int(limits, "wallMs", "limits.wallMs")
    cpu_ms = _positive_int(limits, "cpuMs", "limits.cpuMs")
    player_mem_mb = _positive_int(limits, "playerMemMb", "limits.playerMemMb")
    proc_limit = _positive_int(limits, "procLimit", "limits.procLimit")

    judge_mem_mb = _positive_int(raw, "judgeMemMb", "judgeMemMb")
    evaluation_wall_ms = _positive_int(raw, "evaluationWallMs", "evaluationWallMs")
    max_players = _positive_int(raw, "maxPlayers", "maxPlayers")

    if max_players > len(config.PLAYER_SIDES):
        raise InvalidTask(
            f"maxPlayers is {max_players}; this driver runs at most "
            f"{len(config.PLAYER_SIDES)} players")
    if len(players) > max_players:
        raise InvalidTask(
            f"players names {len(players)} sides but maxPlayers is {max_players}")

    if cpu_ms > wall_ms:
        # Not a limit the driver can honour: CPU time cannot exceed elapsed
        # time, so a pack that says otherwise has its numbers crossed, and
        # whichever one the driver picked would be a guess.
        raise InvalidTask(
            f"limits.cpuMs ({cpu_ms}) is greater than limits.wallMs ({wall_ms}); "
            f"a process cannot use more CPU than wall clock")
    if evaluation_wall_ms <= 2 * wall_ms:
        # The outer clock must outlive the inner ones, or a hung player is
        # killed by the evaluation before its own limit can name it as the
        # slow one -- and the record then says `wall_killed`, blaming nobody.
        #
        # **This is the contract's own rule (§1.2), and the contract's own
        # example (§1.1) violates it**: `evaluationWallMs: 90000` against
        # `limits.wallMs: 60000` is not greater than 2 x 60000. The rule is
        # the one the server's `checkpack` enforces and the one that has a
        # reason; the example is the thing that is wrong. Reported to team A.
        raise InvalidTask(
            f"evaluationWallMs ({evaluation_wall_ms}) must be greater than "
            f"2 x limits.wallMs ({2 * wall_ms})")

    return Task(
        key=key,
        evaluation_id=evaluation_id,
        judge=judge,
        players=players,
        wall_ms=wall_ms,
        cpu_ms=cpu_ms,
        player_mem_mb=player_mem_mb,
        proc_limit=proc_limit,
        judge_mem_mb=judge_mem_mb,
        evaluation_wall_ms=evaluation_wall_ms,
        max_players=max_players,
    )


# --- the pieces ------------------------------------------------------------


def _ident(raw: dict, name: str) -> str:
    """`key` and `evaluationId` both land in paths and log lines."""
    value = raw.get(name)
    if not isinstance(value, str) or not value:
        raise InvalidTask(f"{name} is missing or not a string")
    if not _KEY_RE.match(value):
        raise InvalidTask(
            f"{name} {value!r} must match {config.IDENT_RE} -- it becomes a path "
            f"and appears in log lines")
    return value


def _judge(obj: object) -> Judge:
    """The trusted program: an entry, and the files beside it.

    `files` is checked first because `entry` has to be one of its keys, and
    reporting "entry is not among files" for a package whose `files` was not
    an object would be a misleading message.
    """
    if not isinstance(obj, dict):
        raise InvalidTask("judge is missing or not an object")

    raw_files = obj.get("files")
    if not isinstance(raw_files, dict) or not raw_files:
        raise InvalidTask("judge.files is missing, empty, or not an object")

    total = 0
    files: dict[str, str] = {}
    for name, content in raw_files.items():
        _check_filename(name, "judge.files")
        if not isinstance(content, str) or not content:
            raise InvalidTask(
                f"judge.files[{name!r}] is "
                f"{'empty' if content == '' else type(content).__name__}, "
                f"not a non-empty string")
        files[name] = content
        total += len(content.encode()) + len(name.encode())
        if total > config.MAX_JUDGE_FILES_BYTES:
            raise InvalidTask(
                f"judge.files exceed {config.MAX_JUDGE_FILES_BYTES} bytes; "
                f"the cap is on the whole package")

    entry = obj.get("entry")
    if not isinstance(entry, str) or not entry:
        raise InvalidTask("judge.entry is missing or not a string")
    # The contract (§1.2) says IDENT_RE here, and that cannot be what it
    # meant: IDENT_RE has no dot in it, and every real entry is `judge.py`.
    # The rule that matters is the one a `files` key gets -- a single flat
    # path component -- plus membership, which is checked next. Tightening
    # this back to IDENT_RE would reject both existing packs.
    _check_filename(entry, "judge.entry")
    if entry not in files:
        raise InvalidTask(
            f"judge.entry {entry!r} is not among judge.files "
            f"({', '.join(sorted(files)[:5])}{'...' if len(files) > 5 else ''})")

    return Judge(entry=entry, files=files)


def _players(obj: object, judge: Judge) -> dict[str, Player]:
    """The sides, each with code, language and where its model lives.

    A side that names a resource the pack did not ship is refused here rather
    than at spawn time: the driver copies resources into each player's
    directory, and a missing one would reach the player as `ImportError` in
    the middle of a game.
    """
    if not isinstance(obj, dict) or not obj:
        raise InvalidTask("players is missing, empty, or not an object")

    unknown = set(obj) - set(config.PLAYER_SIDES)
    if unknown:
        raise InvalidTask(
            f"players names {sorted(unknown)}; the sides are "
            f"{list(config.PLAYER_SIDES)}")

    players: dict[str, Player] = {}
    for side, body in obj.items():
        players[side] = _player(side, body, judge)
    return players


def _player(side: str, obj: object, judge: Judge) -> Player:
    if not isinstance(obj, dict):
        raise InvalidTask(f"players.{side} is not an object")

    source = obj.get("source")
    if not isinstance(source, str) or not source:
        raise InvalidTask(f"players.{side}.source is missing or not a string")
    size = len(source.encode())
    if size > config.MAX_SOURCE_BYTES:
        raise InvalidTask(
            f"players.{side}.source is {size} bytes, over the "
            f"{config.MAX_SOURCE_BYTES} byte cap")

    language = obj.get("language")
    if language not in languages.LANGUAGES:
        raise InvalidTask(
            f"players.{side}.language {language!r} is not one of "
            f"{', '.join(languages.NAMES)}; an unknown language would mean "
            f"running the source through the wrong toolchain")

    model_ref = _model_ref(obj.get("modelRef"), side)

    resources = obj.get("resources", [])
    if not isinstance(resources, list):
        raise InvalidTask(f"players.{side}.resources is not an array")
    for name in resources:
        _check_filename(name, f"players.{side}.resources")
        if name not in judge.files:
            raise InvalidTask(
                f"players.{side}.resources names {name!r}, which the pack did "
                f"not ship in judge.files")

    return Player(side=side, source=source, language=language,
                  model_ref=model_ref, resources=tuple(resources))


def _model_ref(value: object, side: str) -> str | None:
    """`null`, or an absolute path that exists right now.

    Checked here rather than at spawn time because the file is on the same
    machine (`最终架构` §七) and "it is not there" is a dispatch problem, not a
    player's. A relative path is refused: it would resolve against whatever
    the driver's cwd happened to be.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise InvalidTask(f"players.{side}.modelRef is not a string or null")
    if not os.path.isabs(value):
        raise InvalidTask(
            f"players.{side}.modelRef {value!r} is not an absolute path")
    if not os.path.isfile(value):
        raise InvalidTask(
            f"players.{side}.modelRef {value!r} does not exist on this host")
    return value


def _check_filename(name: object, where: str) -> None:
    """A name is a path component, not a path.

    Anything that could climb out of the directory it is written into is
    refused as a name rather than sanitised. The newline check is not about
    paths: a name with a newline forges a line in a log.
    """
    if not isinstance(name, str) or not name:
        raise InvalidTask(f"{where} contains a non-string or empty name")
    if len(name.encode()) > config.MAX_FILENAME_BYTES:
        raise InvalidTask(f"{where}: file name too long: {name[:40]!r}...")
    if name in (".", ".."):
        raise InvalidTask(f"{where}: file name {name!r} is a directory reference")
    for bad in ("/", "\\", "\0", "\n", "\r"):
        if bad in name:
            raise InvalidTask(
                f"{where}: file name {name!r} contains {bad!r}; names are flat")


def _positive_int(raw: dict, name: str, label: str) -> int:
    value = raw.get(name)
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


def side_ok(side: object) -> bool:
    """Whether a spawn's name is one the payload actually described.

    New in this interface: `spawn(side)` takes the server's side name, so the
    set of legal names is the payload's, not a pattern. A judge inventing a
    third name has no source to compile.
    """
    return isinstance(side, str) and side in config.PLAYER_SIDES