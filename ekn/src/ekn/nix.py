"""ekn's evaluator, in-process on huggorm.

One `evaluator()` block is one store, one evaluator on it, the YAML builtins,
and Nix's log routed to stderr the way `ekn` wants it. `Value` keeps the lazy
`.attr()` chain `eval.py` is written in: nothing is selected until something
reads the value.

In-process, not in a worker. Nix is stable, and a worker pays only for
massively parallel evaluation (nixidae/nixidae#693).
"""

from __future__ import annotations

import json
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Final

from huggorm import (
    AsyncSession,
    StorePath,
    enable_experimental_feature,
    filter_ansi_escapes,
    get_setting,
    is_experimental_feature,
    load_config,
    parse_flake_ref,
    set_default_verbosity,
    set_setting,
)
from huggorm.attrpath import auto_call, parse_attr_path, select_attr_path

from ekn.nixyaml import register_yaml_primops
from ekn.storecheck import STORE_DIR

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Mapping

    from huggorm import AsyncEvalState, AsyncStore, AsyncValue, LogRecord
    from huggorm.jsonprimop import JsonValue

#: Nix's levels, by number: `nix::Verbosity`.
LEVELS = ("error", "warn", "notice", "info", "talkative", "chatty", "debug", "vomit")
_WARN = LEVELS.index("warn")

#: `nix::resBuildLogLine`: one line a builder printed, in `fields[0]`.
_RES_BUILD_LOG_LINE = 101

#: What `ekn` needs Nix to accept: the set its evaluator has always had.
EXPERIMENTAL_FEATURES = ("flakes", "nix-command", "ca-derivations", "dynamic-derivations", "recursive-nix")

EVAL_CORES: Final = "8"
"""Evaluator threads ekn asks for where nothing else chose. Nix's default is 1.

sg1's render (nixidae/nixidae#1755), same output each run: 42 s on 1
core, 27 s on 4, 25 s on 8, 22 s on 16, with CPU time up by half.
"""


def eval_settings(requested: Mapping[str, str] | None, *, ambient: str | None, override: str | None) -> dict[str, str]:
    """*requested* with `eval-cores` filled in where nothing chose it.

    *ambient* is the process value (`get_setting`): `None` on a Nix without
    parallel evaluation, where the name would raise `UsageError`. A value
    other than Nix's default 1 is the host's choice and stays. *override*
    is `EKN_EVAL_CORES`. The profiler gets one core: its stacks are per
    thread.
    """
    settings = dict(requested or {})
    if ambient is None or "eval-cores" in settings:
        return settings
    if override:
        settings["eval-cores"] = override
    elif "eval-profiler" in settings:
        settings["eval-cores"] = "1"
    elif ambient == "1":
        settings["eval-cores"] = EVAL_CORES
    return settings


@cache
def _configure_process() -> None:
    """Read nix.conf and enable the features, once per process.

    `load_config` first, so a feature the host's nix.conf leaves off is still
    enabled; the settings are process-wide, as `nix` itself has them. A
    feature this Nix does not name is stable in it: Determinate Nix has no
    `flakes` or `nix-command` feature, and refuses to enable one.
    """
    load_config()
    for feature in EXPERIMENTAL_FEATURES:
        if is_experimental_feature(feature):
            enable_experimental_feature(feature)


def store_path(path: str) -> StorePath:
    """A `/nix/store/...` string as a `StorePath`."""
    return StorePath(path.removeprefix(f"{STORE_DIR}/"))


def _plain(record: LogRecord) -> str:
    return filter_ansi_escapes(record.text(), filter_all=True)


def print_record(record: LogRecord) -> None:
    """Every message and build log line, as `--print-build-logs` asks."""
    if record.action() == "result" and record.type() == _RES_BUILD_LOG_LINE:
        fields = record.fields()
        if fields and not fields[0].is_int():
            line = fields[0].text()
            sys.stderr.write(line if line.endswith("\n") else line + "\n")
        return
    if record.action() == "msg" and (message := _plain(record)):
        sys.stderr.write(message + "\n")


def print_warning(record: LogRecord) -> None:
    """Warnings and errors only, and never gated on verbosity.

    A warning is the module system telling the user that their config needs
    attention -- `config.warnings`, a `mkRenamedOptionModule` notice -- and
    `nix build` on the same config prints it. Nix renders the prefix itself:
    "evaluation warning" for one an expression raised, "warning" for its own.
    """
    if record.action() == "msg" and record.level() <= _WARN and (message := _plain(record)):
        sys.stderr.write(message + "\n")


@dataclass(frozen=True)
class Value:
    """A Nix value, and an attribute path below it that is not selected yet."""

    state: AsyncEvalState
    base: AsyncValue
    path: tuple[str, ...] = ()

    def attr(self, name: str) -> Value:
        return Value(self.state, self.base, (*self.path, name))

    async def value(self) -> AsyncValue:
        """The value at the path, selected and forced."""
        selected = await select_attr_path(self.state, self.base, self.path)
        await self.state.force(selected)
        return selected

    async def select(self, attrpath: str) -> Value:
        """Select a Nix attribute path now, so a missing one raises here."""
        return Value(self.state, await select_attr_path(self.state, await self.value(), parse_attr_path(attrpath)))

    async def has_attr(self, name: str) -> bool:
        return await (await self.value()).has(name)

    async def attr_names(self) -> list[str]:
        return list(await (await self.value()).names())

    async def to_python(self) -> JsonValue:
        """The value as plain data: Nix's own `printValueAsJSON`, strict."""
        value: JsonValue = json.loads(await (await self.value()).to_json())
        return value

    async def realise_json(self) -> JsonValue:
        """`to_python`, with every store path its strings name built, and
        each content-addressed placeholder rewritten to the path it became.

        One build for the whole value, of what its strings name and no more.
        """
        value: JsonValue = json.loads(await (await self.value()).realise_json())
        return value

    async def to_json_with_outputs_built(self) -> JsonValue:
        """`realise_json`, with the outputs left in the build store.

        With a separate build store, `realise_json` copies the closure of
        every output back here, and an apply reads none of it: on sg1 that
        was ~22 GB per deploy (nixidae/nixidae#1755).
        """
        value: JsonValue = json.loads(await (await self.value()).to_json_with_outputs_built())
        return value

    async def realise_string(self) -> str:
        """The value as a string, with every store path it names built.

        A derivation coerces to its `outPath`, so this is also how a
        derivation's default output is built.
        """
        return await (await self.value()).realise_string()

    async def apply(self, function: str) -> Value:
        """`(function) value`, with *function* Nix source evaluated here."""
        applied = await (await self.state.eval_expr(function))(await self.value())
        return Value(self.state, applied)

    async def auto_call(self) -> Value:
        """Apply with no arguments, as Nix's `autoCallFunction` does."""
        return Value(self.state, await auto_call(self.state, await self.value()))


@dataclass(frozen=True)
class Evaluator:
    """One session, its default store, and one evaluator on that store."""

    session: AsyncSession
    store: AsyncStore
    state: AsyncEvalState

    async def file(self, path: str) -> Value:
        """A file's value, auto-called as `nix eval --file` does."""
        return await Value(self.state, await self.state.eval_file(path)).auto_call()

    async def flake(self, ref: str) -> Value:
        """A flake's outputs: locked, lock file written, outputs unforced."""
        locked = await self.state.lock_flake(parse_flake_ref(ref))
        try:
            return Value(self.state, await self.state.call_flake(locked))
        finally:
            await locked.aclose()

    async def expr(self, text: str) -> Value:
        return Value(self.state, await self.state.eval_expr(text))

    async def forget_files(self) -> None:
        """Forget every file this evaluator read, so the next read sees disk.

        Every file, not one. An importer keeps its cached answer when only
        the file it imports is forgotten.
        """
        for path in await self.state.cached_files():
            await self.state.forget_file(path)

    @asynccontextmanager
    async def messages(self) -> AsyncIterator[list[str]]:
        """Each message Nix says while the block runs, as plain text.

        Forwarded, not captured: a capture keeps 1024 records, so building
        a closure from an empty store fills it, and a hash mismatch, which
        comes last, is dropped (nixidae/nixidae#1793).
        """
        out: list[str] = []

        def keep(record: LogRecord) -> None:
            if record.action() == "msg":
                out.append(_plain(record))

        async with self.session.forward(self.state, keep, level=_WARN):
            yield out


def trust_keys(keys: Iterable[str]) -> None:
    """Trust signatures by these public keys, for the rest of the process.

    `extra-trusted-public-keys`, as a line of nix.conf. A daemon store
    receives it with the client's options, and pynixd checks a path it adds
    against them (nixidae/nixidae#236): what a build in another store
    (`building_in`) copies back needs its key trusted here.

    Process-wide, as Nix's settings are, and additive: nothing a block can
    take back, so a caller trusts only keys an environment it acts on names.
    """
    keys = [key for key in keys if key]
    if keys:
        _configure_process()
        set_setting("extra-trusted-public-keys", " ".join(keys))


@asynccontextmanager
async def session(*, verbosity: str = "warn") -> AsyncIterator[AsyncSession]:
    """A session for store work alone, such as a closure copy.

    Every store call runs on a pool thread, which keeps records at the
    default level: `verbosity`, never below warn.
    """
    _configure_process()
    set_default_verbosity(max(LEVELS.index(verbosity), _WARN))
    async with AsyncSession() as opened:
        yield opened


@asynccontextmanager
async def evaluator(
    *,
    verbosity: str = "warn",
    print_build_logs: bool = False,
    settings: Mapping[str, str] | None = None,
    build_store: str | None = None,
    eval_cores: str | None = None,
) -> AsyncIterator[Evaluator]:
    """Open an `Evaluator`, and route its log to stderr while it is open.

    The evaluator's own thread is subscribed, so nothing it says reaches
    stderr except what the printer writes: every message and build line with
    `print_build_logs`, warnings and errors without. A thread Nix starts for
    itself -- a substituter, a file transfer -- keeps records at the default
    level, which this sets to `verbosity` and never below warn.

    `build_store`, a store URI, builds there instead: Nix's `--eval-store`
    split, with this session's default store as the eval store.

    `eval_cores` overrides the evaluator threads (`eval_settings`).
    """
    _configure_process()
    settings = eval_settings(settings, ambient=get_setting("eval-cores"), override=eval_cores)
    level = max(LEVELS.index(verbosity), _WARN)
    set_default_verbosity(level)
    async with AsyncSession() as session:
        store = session.store()
        builder = session.store(build_store) if build_store else None
        state = session.eval(store, settings or None, builder)
        await register_yaml_primops(state)
        printer = print_record if print_build_logs else print_warning
        async with session.forward(state, printer, level=level):
            yield Evaluator(session, store, state)


__all__ = [
    "EXPERIMENTAL_FEATURES",
    "LEVELS",
    "Evaluator",
    "Value",
    "evaluator",
    "print_record",
    "print_warning",
    "session",
    "store_path",
    "trust_keys",
]
