from __future__ import annotations

import gc
import sys
import threading
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass
from functools import wraps
from types import TracebackType
from typing import Any, overload

from muxtools import debug, error
from vsengine.policy import ManagedEnvironment, Policy, ThreadLocalStore
from vstools import core, vs

from .source import is_previewing

__all__ = ["VSEnvironment", "vs_env"]

type AffinityThreads = int | float | range | tuple[int, int] | list[int]

_policy_lock = threading.RLock()
_policy: Policy | None = None
_active_count = 0


@dataclass(slots=True)
class _ActiveFrame:
    managed_env: ManagedEnvironment | None = None
    use_ctx: AbstractContextManager[None] | None = None
    owns_policy: bool = False
    passthrough: bool = False
    prev_affinity: list[int] | None = None


def _release_gpu_caches() -> None:
    torch = sys.modules.get("torch")
    if torch is None:
        return
    cuda = getattr(torch, "cuda", None)
    if cuda is not None and cuda.is_initialized():
        cuda.empty_cache()


def _acquire_policy(explicit_policy: Policy | None, caller: Any) -> tuple[Policy | None, bool, bool]:
    """
    Returns `(policy, owns_policy, passthrough)`.
    """
    global _policy, _active_count

    with _policy_lock:
        if explicit_policy is not None:
            if not explicit_policy.is_registered:
                raise error("The provided vsengine Policy is not registered.", caller)
            return explicit_policy, False, False

        if _policy is not None and _policy.is_registered:
            _active_count += 1
            return _policy, True, False

        if vs.has_policy():
            if is_previewing():
                debug("Previewer environment detected; reusing active VapourSynth environment.", caller)
                return None, False, True

            try:
                is_standalone = vs.get_current_environment().single
            except RuntimeError:
                is_standalone = False

            if is_standalone:
                raise error(
                    "Cannot create an isolated VapourSynth environment because VapourSynth's default standalone environment is already active.\n"
                    "Make sure no VapourSynth operations (such as core access or clip indexing) run before entering vs_env.",
                    caller,
                )

            raise error(
                "Cannot register a VapourSynth environment policy because another policy is already registered.\n"
                "Pass `policy=...` if you want to reuse an existing vsengine Policy.",
                caller,
            )

        policy = Policy(ThreadLocalStore())
        policy.register()
        _policy = policy
        _active_count = 1
        return policy, True, False


def _release_managed_policy() -> None:
    global _policy, _active_count

    with _policy_lock:
        if _active_count > 0:
            _active_count -= 1

        if _active_count == 0 and _policy is not None:
            policy = _policy
            _policy = None
            if policy.is_registered:
                policy.unregister()


def _get_process_affinity() -> list[int] | None:
    import psutil

    proc = psutil.Process()
    get_affinity = getattr(proc, "cpu_affinity", None)
    if get_affinity is None:
        return None
    return list(get_affinity())


def _restore_process_affinity(affinity: list[int] | None) -> None:
    if affinity is None:
        return
    import psutil

    proc = psutil.Process()
    set_affinity = getattr(proc, "cpu_affinity", None)
    if set_affinity is not None:
        with suppress(OSError, ValueError):
            set_affinity(affinity)


class VSEnvironment(AbstractContextManager[ManagedEnvironment | vs.Environment]):
    """
    Reusable, thread-safe VapourSynth environment manager that isolates each run in its own
    VapourSynth core and releases its resources on exit.

    Works both as a context manager (`with vs_env():`) and as a decorator (`@vs_env` / `@vs_env(...)`).
    """

    def __init__(
        self,
        *,
        threads: AffinityThreads | None = None,
        max_cache: int | None = None,
        reserve: Iterable[int] | None = None,
        flags: int = vs.DISABLE_LIBRARY_UNLOADING,
        logger: bool | Callable[[int, str], None] = False,
        policy: Policy | None = None,
    ) -> None:
        self.threads = threads
        self.max_cache = max_cache
        self.reserve = tuple(reserve) if reserve is not None else None
        self.flags = flags
        self.logger = logger
        self.policy = policy
        self._local = threading.local()

    def _stack(self) -> list[_ActiveFrame]:
        stack: list[_ActiveFrame] | None = getattr(self._local, "stack", None)
        if stack is None:
            stack = []
            self._local.stack = stack
        return stack

    def __enter__(self) -> ManagedEnvironment | vs.Environment:
        policy, owns_policy, passthrough = _acquire_policy(self.policy, self)

        if passthrough or policy is None:
            self._stack().append(_ActiveFrame(passthrough=True))
            return vs.get_current_environment()

        managed_env: ManagedEnvironment | None = None
        use_ctx: AbstractContextManager[None] | None = None
        prev_affinity: list[int] | None = None
        try:
            managed_env = policy.new_environment(flags_creation=self.flags, logger=self.logger)
            use_ctx = managed_env.use()
            use_ctx.__enter__()

            if self.threads is not None or self.max_cache is not None or self.reserve is not None:
                prev_affinity = _get_process_affinity()
                core.set_affinity(threads=self.threads, max_cache=self.max_cache, reserve=self.reserve)
        except BaseException:
            _restore_process_affinity(prev_affinity)
            if use_ctx is not None:
                use_ctx.__exit__(*sys.exc_info())
            if managed_env is not None:
                managed_env.dispose()
            if owns_policy:
                _release_managed_policy()
            raise

        self._stack().append(_ActiveFrame(managed_env=managed_env, use_ctx=use_ctx, owns_policy=owns_policy, prev_affinity=prev_affinity))
        return managed_env

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        stack = self._stack()
        if not stack:
            return

        frame = stack.pop()
        if frame.passthrough:
            return

        managed_env = frame.managed_env
        use_ctx = frame.use_ctx
        owns_policy = frame.owns_policy
        prev_affinity = frame.prev_affinity
        del frame

        try:
            try:
                if managed_env is not None and not managed_env.disposed and managed_env.vs_environment.alive:
                    vs.clear_outputs()
                    managed_env.core.clear_cache()
            finally:
                if use_ctx is not None:
                    use_ctx.__exit__(exc_type, exc_val, exc_tb)
                    del use_ctx
        finally:
            try:
                if managed_env is not None:
                    managed_env.dispose()
            finally:
                del managed_env
                _restore_process_affinity(prev_affinity)
                gc.collect()
                _release_gpu_caches()

                if owns_policy:
                    _release_managed_policy()

    def __call__[**P, R](self, func: Callable[P, R]) -> Callable[P, R]:
        @wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            with self:
                return func(*args, **kwargs)

        return wrapper


@overload
def vs_env[**P, R](func: Callable[P, R], /) -> Callable[P, R]: ...


@overload
def vs_env(
    func: None = None,
    /,
    *,
    threads: AffinityThreads | None = None,
    max_cache: int | None = None,
    reserve: Iterable[int] | None = None,
    flags: int = vs.DISABLE_LIBRARY_UNLOADING,
    logger: bool | Callable[[int, str], None] = False,
    policy: Policy | None = None,
) -> VSEnvironment: ...


def vs_env(
    func: Callable[..., Any] | None = None,
    /,
    *,
    threads: AffinityThreads | None = None,
    max_cache: int | None = None,
    reserve: Iterable[int] | None = None,
    flags: int = vs.DISABLE_LIBRARY_UNLOADING,
    logger: bool | Callable[[int, str], None] = False,
    policy: Policy | None = None,
) -> Callable[..., Any] | VSEnvironment:
    """
    Run VapourSynth code in an isolated environment and release its core and caches on exit.

    Can be used as a bare decorator (`@vs_env`), a configured decorator (`@vs_env(max_cache=32000)`),
    or a context manager (`with vs_env():`).

    When any of `threads`, `max_cache`, or `reserve` is provided, delegates to `vstools.core.set_affinity(...)`
    for the environment and restores the previous process CPU affinity on exit.

    :param threads:         CPU core affinity / thread count passed to `core.set_affinity`
                            (int, float fraction, range, `(start, stop)` tuple, or list of core indices).
    :param max_cache:       Maximum VapourSynth frame buffer cache size in MiB, passed to `core.set_affinity`.
    :param reserve:         CPU core indices to exclude, passed to `core.set_affinity`.
    :param flags:           VapourSynth `CoreCreationFlags` used when creating the environment.
                            Defaults to `DISABLE_LIBRARY_UNLOADING`.
    :param logger:          Logger option forwarded to `vsengine.Policy.new_environment`.
    :param policy:          Optional already-registered `vsengine.Policy` to use instead of managing one automatically.
    """
    env = VSEnvironment(
        threads=threads,
        max_cache=max_cache,
        reserve=reserve,
        flags=flags,
        logger=logger,
        policy=policy,
    )
    if func is not None:
        return env(func)
    return env
