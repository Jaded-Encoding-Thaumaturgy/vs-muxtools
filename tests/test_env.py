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


def test_decorator_loop_isolates_and_destroys_cores() -> None:
    _run_isolated(
        """
        import psutil
        from vstools import vs, core
        from vsmuxtools import vs_env

        seen_envs: list[vs.Environment] = []
        seen_core_ids: list[int] = []

        @vs_env
        def run_bare(idx: int) -> int:
            c = core.std.BlankClip(width=64, height=64, length=5)
            c.get_frame(0).close()
            seen_core_ids.append(id(vs.core.core))
            seen_envs.append(vs.get_current_environment())
            return idx * 2

        for i in range(3):
            assert run_bare(i) == i * 2
            assert not seen_envs[-1].alive
            assert not vs.has_policy()

        assert len(set(seen_core_ids)) == 3

        initial_affinity = list(psutil.Process().cpu_affinity())
        target_cpus = initial_affinity[: min(4, len(initial_affinity))]
        reserved = [target_cpus[0]] if len(target_cpus) > 1 else []
        expected_cpus = [cpu for cpu in target_cpus if cpu not in reserved]

        @vs_env(max_cache=256, threads=target_cpus, reserve=reserved or None)
        def run_configured() -> tuple[int, int, list[int]]:
            c = core.std.BlankClip(width=64, height=64, length=2)
            c.get_frame(0).close()
            seen_envs.append(vs.get_current_environment())
            return int(core.max_cache_size), int(core.num_threads), sorted(psutil.Process().cpu_affinity())

        assert run_configured() == (256, len(expected_cpus), sorted(expected_cpus))
        assert sorted(psutil.Process().cpu_affinity()) == sorted(initial_affinity)
        assert not seen_envs[-1].alive
        assert not vs.has_policy()
        """
    )


def test_context_manager_reusable_and_nested() -> None:
    _run_isolated(
        """
        from vstools import vs, core
        from vsmuxtools import vs_env

        env_cfg = vs_env(max_cache=128)
        for _ in range(2):
            with env_cfg as env:
                clip = core.std.BlankClip(width=64, height=64, length=4)
                clip.get_frame(0).close()
                assert int(core.max_cache_size) == 128
            assert env.disposed
            assert not vs.has_policy()

        with vs_env() as outer_env:
            outer_clip = core.std.BlankClip(width=64, height=64, length=3)
            outer_clip.set_output(0)
            outer_id = id(vs.core.core)

            with vs_env() as inner_env:
                inner_clip = core.std.BlankClip(width=32, height=32, length=2)
                inner_clip.set_output(0)
                assert id(vs.core.core) != outer_id
                assert inner_env is not outer_env

            assert inner_env.disposed
            # Outer environment and outputs must remain intact after inner exits.
            assert id(vs.core.core) == outer_id
            assert 0 in vs.get_outputs()
            outer_clip.get_frame(0).close()

        assert outer_env.disposed
        assert not vs.has_policy()
        """
    )


def test_src_file_reusable_across_environments() -> None:
    _run_isolated(
        f"""
        from pathlib import Path
        from vstools import vs
        from vsmuxtools import FileInfo, vs_env

        source = FileInfo(Path({str(SAMPLE_FILE)!r}), trim=(2, 5), cachemode=0, showprogress=False)
        assert not vs.has_policy()

        @vs_env
        def read_once() -> int:
            clip = source.src_cut
            frame = clip.get_frame(0)
            width = frame.width
            frame.close()
            return width

        w1 = read_once()
        assert getattr(source, "clip", None) is None
        assert getattr(source, "clip_cut", None) is None

        w2 = read_once()
        assert w1 == w2 > 0
        assert getattr(source, "clip", None) is None
        assert getattr(source, "clip_cut", None) is None
        assert not vs.has_policy()
        """
    )


def test_flat_for_loop_invalidates_nodes_and_disposes_env() -> None:
    _run_isolated(
        """
        from vstools import vs, core
        from vsmuxtools import vs_env

        for _ in range(3):
            with vs_env() as env:
                clip = core.std.BlankClip(width=64, height=64, length=3)
                clip.get_frame(0).close()
            assert env.disposed
            try:
                clip.get_frame(0).close()
            except vs.Error:
                pass
            else:
                raise AssertionError("Expected invalidated VideoNode to raise vs.Error")

        assert not vs.has_policy()
        """
    )


def test_exception_disposes_env_and_restores_state() -> None:
    _run_isolated(
        """
        import psutil
        from vstools import vs, core
        from vsmuxtools import vs_env

        initial_affinity = list(psutil.Process().cpu_affinity())
        target_cpus = initial_affinity[: min(2, len(initial_affinity))]
        captured_env: list[vs.Environment] = []

        @vs_env(max_cache=128, threads=target_cpus)
        def failing() -> None:
            clip = core.std.BlankClip(width=64, height=64, length=2)
            captured_env.append(vs.get_current_environment())
            raise ValueError(f"boom {clip.width}")

        try:
            failing()
        except ValueError as err:
            assert "boom 64" in str(err)
        else:
            raise AssertionError("Expected ValueError")

        assert not captured_env[0].alive
        assert not vs.has_policy()
        assert sorted(psutil.Process().cpu_affinity()) == sorted(initial_affinity)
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

        with Policy(ThreadLocalStore()) as custom_policy:
            with vs_env(policy=custom_policy) as env:
                c = core.std.BlankClip(width=64, height=64, length=2)
                c.get_frame(0).close()
            assert env.disposed
            assert custom_policy.is_registered

        # After vs_env unregisters its managed policy, normal standalone VS usage still works.
        with vs_env():
            _ = core.std.BlankClip()
        assert not vs.has_policy()

        standalone_clip = core.std.BlankClip(width=32, height=32, length=2)
        standalone_clip.get_frame(0).close()
        assert vs.has_policy()
        """
    )
