import subprocess
import sys
import textwrap
from pathlib import Path

SAMPLE_FILE = Path(__file__).parent / "test-data" / "sample-files" / "H264-10bit-FLAC-sample.mkv"


def _run_isolated(code: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"Subprocess failed with exit code {result.returncode}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}")
    return result


def test_decorator_loop_isolates_and_releases_cores() -> None:
    _run_isolated(
        """
        import weakref
        from vstools import vs, core
        from vsmuxtools import vs_env
        import vsmuxtools.utils.env as env_mod

        warnings: list[str] = []
        env_mod.warn = lambda msg, caller=None: warnings.append(msg)

        core_refs: list[weakref.ReferenceType[vs.Core]] = []
        core_ids: list[int] = []

        @vs_env
        def run_bare(idx: int) -> int:
            c = core.std.BlankClip(width=64, height=64, length=5)
            c.get_frame(0).close()
            core_ids.append(id(vs.core.core))
            core_refs.append(weakref.ref(vs.core.core))
            return idx * 2

        for i in range(3):
            assert run_bare(i) == i * 2
            assert core_refs[-1]() is None, f"core from iteration {i} was not released"
            assert not vs.has_policy()

        assert len(set(core_ids)) == 3
        assert not warnings

        import psutil
        initial_affinity = list(psutil.Process().cpu_affinity())
        target_cpus = initial_affinity[: min(4, len(initial_affinity))]
        reserved = [target_cpus[0]] if len(target_cpus) > 1 else []
        expected_cpus = [cpu for cpu in target_cpus if cpu not in reserved]

        @vs_env(max_cache=256, threads=target_cpus, reserve=reserved or None)
        def run_configured() -> tuple[int, int, list[int]]:
            c = core.std.BlankClip(width=64, height=64, length=2)
            c.get_frame(0).close()
            core_refs.append(weakref.ref(vs.core.core))
            return int(core.max_cache_size), int(core.num_threads), sorted(psutil.Process().cpu_affinity())

        assert run_configured() == (256, len(expected_cpus), sorted(expected_cpus))
        assert sorted(psutil.Process().cpu_affinity()) == sorted(initial_affinity)
        assert core_refs[-1]() is None
        assert not vs.has_policy()
        assert not warnings
        """
    )


def test_context_manager_reusable_and_nested() -> None:
    _run_isolated(
        """
        import weakref
        from vstools import vs, core
        from vsmuxtools import vs_env

        env_cfg = vs_env(max_cache=128)
        refs: list[weakref.ReferenceType[vs.Core]] = []

        def work() -> int:
            clip = core.std.BlankClip(width=64, height=64, length=4)
            clip.get_frame(0).close()
            refs.append(weakref.ref(vs.core.core))
            return int(core.max_cache_size)

        for _ in range(2):
            with env_cfg as env:
                assert env is not None
                assert work() == 128
            assert refs[-1]() is None
            assert not vs.has_policy()

        outer_ref: weakref.ReferenceType[vs.Core] | None = None
        inner_ref: weakref.ReferenceType[vs.Core] | None = None

        def run_nested() -> None:
            global outer_ref, inner_ref
            with vs_env() as outer_env:
                outer_clip = core.std.BlankClip(width=64, height=64, length=3)
                outer_clip.set_output(0)
                outer_id = id(vs.core.core)
                outer_ref = weakref.ref(vs.core.core)

                def inner_work() -> int:
                    global inner_ref
                    inner_clip = core.std.BlankClip(width=32, height=32, length=2)
                    inner_clip.set_output(0)
                    inner_ref = weakref.ref(vs.core.core)
                    return id(vs.core.core)

                with vs_env() as inner_env:
                    inner_id = inner_work()
                    assert inner_id != outer_id
                    assert inner_env is not outer_env

                assert inner_ref is not None and inner_ref() is None
                # Outer environment and outputs must remain intact after inner exits.
                assert id(vs.core.core) == outer_id
                assert 0 in vs.get_outputs()
                outer_clip.get_frame(0).close()

        run_nested()
        assert outer_ref is not None and outer_ref() is None
        assert not vs.has_policy()
        """
    )


def test_src_file_reusable_across_environments() -> None:
    _run_isolated(
        f"""
        import weakref
        from pathlib import Path
        from vstools import vs
        from vsmuxtools import FileInfo, vs_env

        source = FileInfo(Path({str(SAMPLE_FILE)!r}), trim=(2, 5), cachemode=0, showprogress=False)
        assert not vs.has_policy()

        refs: list[weakref.ReferenceType[vs.Core]] = []

        @vs_env
        def read_once() -> int:
            clip = source.src_cut
            frame = clip.get_frame(0)
            width = frame.width
            frame.close()
            refs.append(weakref.ref(vs.core.core))
            return width

        w1 = read_once()
        assert refs[-1]() is None
        assert getattr(source, "clip", None) is None
        assert getattr(source, "clip_cut", None) is None

        w2 = read_once()
        assert w1 == w2 > 0
        assert refs[-1]() is None
        assert getattr(source, "clip", None) is None
        assert getattr(source, "clip_cut", None) is None
        assert not vs.has_policy()
        """
    )


def test_flat_for_loop_releases_core_and_invalidates_nodes() -> None:
    _run_isolated(
        """
        import weakref
        from vstools import vs, core
        from vsmuxtools import vs_env
        import vsmuxtools.utils.env as env_mod

        warnings: list[str] = []
        env_mod.warn = lambda msg, caller=None: warnings.append(msg)

        refs: list[weakref.ReferenceType[vs.Core]] = []
        for _ in range(3):
            with vs_env():
                clip = core.std.BlankClip(width=64, height=64, length=3)
                clip.get_frame(0).close()
                refs.append(weakref.ref(vs.core.core))
            # Even with `clip` still bound in the loop scope, VapourSynth invalidates it and frees the core.
            assert refs[-1]() is None
            try:
                clip.get_frame(0).close()
            except vs.Error:
                pass
            else:
                raise AssertionError("Expected invalidated VideoNode to raise vs.Error")

        assert not warnings
        assert not vs.has_policy()
        """
    )


def test_leak_warning_and_exception_recovery() -> None:
    _run_isolated(
        """
        import weakref
        from vstools import vs, core
        from vsmuxtools import vs_env
        import vsmuxtools.utils.env as env_mod

        warnings: list[str] = []
        env_mod.warn = lambda msg, caller=None: warnings.append(msg)

        leaked_holder: list[object] = []
        leaked_ref: weakref.ReferenceType[vs.Core] | None = None

        @vs_env
        def leaky() -> None:
            global leaked_ref
            _ = core.std.BlankClip(width=64, height=64, length=2)
            leaked_holder.append(vs.core.core.std)
            leaked_ref = weakref.ref(vs.core.core)

        leaky()
        assert leaked_ref is not None and leaked_ref() is not None
        assert len(warnings) == 1
        assert "still alive" in warnings[0]

        # Once the external reference is dropped, entering vs_env drains the previous core.
        leaked_holder.clear()
        with vs_env():
            assert leaked_ref() is None

        # Exceptions should not emit false-positive leak warnings, and next entry drains cleanly.
        warnings.clear()
        exc_ref: weakref.ReferenceType[vs.Core] | None = None

        @vs_env
        def failing() -> None:
            global exc_ref
            plugin = vs.core.core.std
            clip = plugin.BlankClip(width=64, height=64, length=2)
            exc_ref = weakref.ref(vs.core.core)
            raise ValueError(f"boom {clip.width}")

        try:
            failing()
        except ValueError as err:
            assert "boom 64" in str(err)
        else:
            raise AssertionError("Expected ValueError")

        assert not warnings
        with vs_env():
            assert exc_ref is not None and exc_ref() is None
        """
    )


def test_standalone_policy_raises_clear_error() -> None:
    _run_isolated(
        """
        from vstools import vs, core
        from vsmuxtools import vs_env

        _ = core.std.BlankClip()
        assert vs.has_policy()

        try:
            with vs_env():
                pass
        except Exception as err:
            assert "standalone environment is already active" in str(err)
        else:
            raise AssertionError("Expected error when standalone environment is active")
        """
    )


def test_previewer_passthrough() -> None:
    _run_isolated(
        """
        import sys
        from types import ModuleType
        from vsengine.policy import Policy, ThreadLocalStore
        from vstools import vs, core
        from vsmuxtools import vs_env

        sys.modules["__vsview__"] = ModuleType("__vsview__")

        with Policy(ThreadLocalStore()) as preview_policy, preview_policy.new_environment() as preview_env, preview_env.use():
            preview_core_id = id(vs.core.core)

            with vs_env() as active_env:
                assert active_env == preview_env.vs_environment
                clip = core.std.BlankClip(width=64, height=64, length=3)
                assert id(vs.core.core) == preview_core_id

            # Previewer environment must remain alive and clip must remain usable.
            assert not preview_env.disposed
            clip.get_frame(0).close()
        """
    )


def test_explicit_policy_and_post_exit_standalone_fallback() -> None:
    _run_isolated(
        """
        import weakref
        from vsengine.policy import Policy, ThreadLocalStore
        from vstools import vs, core
        from vsmuxtools import vs_env

        unregistered = Policy(ThreadLocalStore())
        try:
            with vs_env(policy=unregistered):
                pass
        except Exception as err:
            assert "not registered" in str(err)
        else:
            raise AssertionError("Expected error for unregistered policy")

        ref: weakref.ReferenceType[vs.Core] | None = None
        with Policy(ThreadLocalStore()) as custom_policy:
            def run_under_custom() -> None:
                global ref
                with vs_env(policy=custom_policy):
                    c = core.std.BlankClip(width=64, height=64, length=2)
                    c.get_frame(0).close()
                    ref = weakref.ref(vs.core.core)

            run_under_custom()
            assert custom_policy.is_registered
            assert ref is not None and ref() is None

        # After vs_env unregisters its managed policy, normal standalone VS usage still works.
        with vs_env():
            _ = core.std.BlankClip()
        assert not vs.has_policy()

        standalone_clip = core.std.BlankClip(width=32, height=32, length=2)
        standalone_clip.get_frame(0).close()
        assert vs.has_policy()
        """
    )
