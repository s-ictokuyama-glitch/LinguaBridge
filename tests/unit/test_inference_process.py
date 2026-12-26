import asyncio
from contextlib import asynccontextmanager
from functools import partial
import os
from pathlib import Path
import time
from types import MethodType

import psutil
import pytest

from server.inference import InferenceFailed, InferenceSucceeded, InferenceTimedOut
from server.inference_process import ProcessInferenceRunner
from server.model_files import TranslationModelError


class ProbeEngine:
    def __init__(self, directory, *, slow_start=False, fail_start=False):
        self.directory = Path(directory)
        self.slow_start = slow_start
        self.fail_start = fail_start

    def warmup(self):
        (self.directory / f"loaded-{os.getpid()}").touch()
        if self.slow_start:
            self._wait("startup")
        if self.fail_start:
            raise TranslationModelError("モデルを展開し直してください")

    def _wait(self, name):
        marker = self.directory / f"entered-{name}"
        pid = os.getpid()
        pending = marker.with_suffix(f".{pid}.tmp")
        pending.write_text(str(pid))
        pending.replace(marker)
        while not (self.directory / f"release-{name}").exists():
            time.sleep(0.01)

    def translate(self, text, lang):
        if text.startswith("hang"):
            self._wait(text)
        if text == "timeout-error":
            raise TimeoutError("model timeout")
        if text == "model-error":
            raise TranslationModelError("モデルを展開し直してください")
        if text == "crash":
            os._exit(23)
        if text == "unpicklable":
            return lambda: None
        return os.getpid(), text, lang


async def wait_for(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


async def prepared(directory, **kwargs):
    factory = partial(ProbeEngine, directory, **kwargs)
    engine = factory()
    runner = ProcessInferenceRunner(engine, factory, startup_timeout_s=5, name="test")
    result = await runner.run(engine.warmup, timeout=5)
    assert isinstance(result, InferenceSucceeded), result
    return engine, runner


def loaded_pids(directory):
    return [int(p.name.removeprefix("loaded-")) for p in directory.glob("loaded-*")]


def assert_reaped(directory):
    assert loaded_pids(directory)
    assert all(not psutil.pid_exists(pid) for pid in loaded_pids(directory))


def test_hang_timeout_reaps_old_process_and_next_request_succeeds(tmp_path):
    async def scenario():
        engine, runner = await prepared(tmp_path)
        try:
            result = await runner.run(partial(engine.translate, "hang-first", "en"), timeout=0.2)
            assert isinstance(result, InferenceTimedOut)
            old_pid = int((tmp_path / "entered-hang-first").read_text())
            assert not psutil.pid_exists(old_pid)
            assert not (tmp_path / "release-hang-first").exists()
            result = await runner.run(partial(engine.translate, "next", "zh"), timeout=5)
            assert isinstance(result, InferenceSucceeded)
            assert result.value[0] != old_pid
            assert result.value[1:] == ("next", "zh")
            assert len(loaded_pids(tmp_path)) == 2
        finally:
            await runner.aclose()
        assert_reaped(tmp_path)

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_waiter", [False, True])
def test_waiting_request_cannot_retire_the_active_generation(tmp_path, cancel_waiter):
    async def scenario():
        engine, runner = await prepared(tmp_path)
        active = asyncio.create_task(runner.run(partial(engine.translate, "hang-active", "en"), timeout=None))
        try:
            await wait_for((tmp_path / "entered-hang-active").exists)
            pid = int((tmp_path / "entered-hang-active").read_text())
            waiting = asyncio.create_task(runner.run(partial(engine.translate, "queued", "zh"), timeout=0.05))
            if cancel_waiter:
                await asyncio.sleep(0)
                waiting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
            else:
                assert isinstance(await waiting, InferenceTimedOut)
            assert psutil.pid_exists(pid)
            assert not active.done()
            (tmp_path / "release-hang-active").touch()
            result = await active
            assert isinstance(result, InferenceSucceeded)
            assert result.value == (pid, "hang-active", "en")
            result = await runner.run(partial(engine.translate, "last", "zh"), timeout=1)
            assert result.value == (pid, "last", "zh")
        finally:
            await runner.aclose()
            await asyncio.gather(active, return_exceptions=True)
        assert_reaped(tmp_path)

    asyncio.run(scenario())


def test_cancelled_active_request_is_reaped_before_replacement(tmp_path):
    async def scenario():
        engine, runner = await prepared(tmp_path)
        task = asyncio.create_task(runner.run(partial(engine.translate, "hang-cancel", "en"), timeout=None))
        try:
            await wait_for((tmp_path / "entered-hang-cancel").exists)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert_reaped(tmp_path)
            outcome = await runner.run(partial(engine.translate, "next", "zh"), timeout=5)
            assert isinstance(outcome, InferenceSucceeded)
        finally:
            await runner.aclose()
        assert_reaped(tmp_path)

    asyncio.run(scenario())


def test_short_deadlines_share_startup_and_do_not_restart_it(tmp_path):
    async def scenario():
        factory = partial(ProbeEngine, tmp_path, slow_start=True)
        engine = factory()
        runner = ProcessInferenceRunner(engine, factory, startup_timeout_s=5)
        try:
            first = await runner.run(partial(engine.translate, "first", "en"), timeout=0.05)
            assert isinstance(first, InferenceTimedOut)
            await wait_for((tmp_path / "entered-startup").exists)
            for _ in range(3):
                result = await runner.run(partial(engine.translate, "waiting", "zh"), timeout=0.05)
                assert isinstance(result, InferenceTimedOut)
            assert len(loaded_pids(tmp_path)) == 1
            (tmp_path / "release-startup").touch()
            result = await runner.run(partial(engine.translate, "next", "en"), timeout=5)
            assert isinstance(result, InferenceSucceeded)
            assert len(loaded_pids(tmp_path)) == 1
        finally:
            await runner.aclose()
        assert_reaped(tmp_path)

    asyncio.run(scenario())


@pytest.mark.parametrize("startup_timeout_s", [0, -1, float("inf"), float("-inf"), float("nan")])
def test_startup_budget_must_be_positive_and_finite(tmp_path, startup_timeout_s):
    factory = partial(ProbeEngine, tmp_path)
    with pytest.raises(ValueError, match="startup_timeout_s"):
        ProcessInferenceRunner(factory(), factory, startup_timeout_s=startup_timeout_s)


def test_startup_deadline_fails_initial_request_without_request_timeout(tmp_path):
    async def scenario():
        factory = partial(ProbeEngine, tmp_path, slow_start=True)
        engine = factory()
        runner = ProcessInferenceRunner(engine, factory, startup_timeout_s=1.5)
        try:
            result = await asyncio.wait_for(runner.run(engine.warmup, timeout=None), 4)
            assert isinstance(result, InferenceFailed)
            assert isinstance(result.error, TimeoutError)
            assert_reaped(tmp_path)
        finally:
            await runner.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_waiter", [False, True])
def test_abandoned_startup_expires_without_new_requests(tmp_path, cancel_waiter):
    async def scenario():
        factory = partial(ProbeEngine, tmp_path, slow_start=True)
        engine = factory()
        runner = ProcessInferenceRunner(engine, factory, startup_timeout_s=1.5)
        task = asyncio.create_task(runner.run(engine.warmup, timeout=None if cancel_waiter else 0.1))
        try:
            await wait_for((tmp_path / "entered-startup").exists)
            pid = int((tmp_path / "entered-startup").read_text())
            if cancel_waiter:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert isinstance(await task, InferenceTimedOut)
            assert psutil.pid_exists(pid)
            await wait_for(lambda: not psutil.pid_exists(pid))
            (tmp_path / "release-startup").touch()
            result = await runner.run(partial(engine.translate, "recovered", "zh"), timeout=5)
            assert isinstance(result, InferenceSucceeded)
            assert result.value[1:] == ("recovered", "zh")
            assert result.value[0] != pid
        finally:
            await runner.aclose()
            await asyncio.gather(task, return_exceptions=True)
        assert_reaped(tmp_path)

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["recovered", "hang-recovered"])
def test_first_request_after_startup_expiry_keeps_its_inference_budget(tmp_path, operation):
    async def scenario():
        factory = partial(ProbeEngine, tmp_path, slow_start=True)
        engine = factory()
        runner = ProcessInferenceRunner(engine, factory, startup_timeout_s=1.5)
        try:
            assert isinstance(await runner.run(engine.warmup, timeout=0.1), InferenceTimedOut)
            marker = tmp_path / "entered-startup"
            await wait_for(marker.exists)
            old_pid = int(marker.read_text())
            await wait_for(lambda: not psutil.pid_exists(old_pid))
            marker.unlink()
            task = asyncio.create_task(runner.run(partial(engine.translate, operation, "zh"), timeout=0.2))
            await wait_for(marker.exists)
            await asyncio.sleep(0.3)
            (tmp_path / "release-startup").touch()
            result = await asyncio.wait_for(task, 2)
            if operation == "hang-recovered":
                assert isinstance(result, InferenceTimedOut)
                assert (tmp_path / "entered-hang-recovered").exists()
                assert_reaped(tmp_path)
            else:
                assert isinstance(result, InferenceSucceeded)
                assert result.value == (int(marker.read_text()), operation, "zh")
        finally:
            await runner.aclose()
        assert_reaped(tmp_path)

    asyncio.run(scenario())


@asynccontextmanager
async def startup_probe(directory, *, unload_first=True, startup_timeout_s=5, on_state_change=None):
    factory = partial(ProbeEngine, directory, slow_start=True)
    engine = factory()
    runner = ProcessInferenceRunner(
        engine, factory, startup_timeout_s=startup_timeout_s, on_state_change=on_state_change,
    )
    marker = directory / "entered-startup"
    release = directory / "release-startup"
    try:
        if unload_first:
            release.touch()
            assert isinstance(await runner.run(engine.warmup, timeout=5), InferenceSucceeded)
            assert await runner.unload()
            marker.unlink()
            release.unlink()
        yield engine, runner, marker, release
    finally:
        release.touch()
        await runner.aclose()
    assert_reaped(directory)


@pytest.mark.parametrize("operation", ["first", "hang-first"])
@pytest.mark.parametrize("unload_first", [False, True], ids=["initial", "after-idle"])
def test_request_during_warmup_keeps_its_inference_budget(tmp_path, operation, unload_first):
    async def scenario():
        async with startup_probe(tmp_path, unload_first=unload_first) as probe:
            engine, runner, marker, release = probe
            warmup = asyncio.create_task(runner.run(engine.warmup, timeout=None))
            await wait_for(marker.exists)
            first = asyncio.create_task(runner.run(partial(engine.translate, operation, "zh"), timeout=0.2))
            await asyncio.sleep(0.3)
            release.touch()
            assert isinstance(await warmup, InferenceSucceeded)
            result = await asyncio.wait_for(first, 2)
            if operation == "hang-first":
                assert isinstance(result, InferenceTimedOut)
                assert (tmp_path / "entered-hang-first").exists()
                assert_reaped(tmp_path)
            else:
                assert isinstance(result, InferenceSucceeded), result
                assert result.value == (int(marker.read_text()), operation, "zh")

    asyncio.run(scenario())


def test_cancelled_warmup_and_unload_do_not_cancel_the_waiting_request(tmp_path):
    async def scenario():
        async with startup_probe(tmp_path) as (engine, runner, marker, release):
            warmup = asyncio.create_task(runner.run(engine.warmup, timeout=None))
            await wait_for(marker.exists)
            first = asyncio.create_task(runner.run(partial(engine.translate, "first", "zh"), timeout=0.2))
            await asyncio.sleep(0)
            warmup.cancel()
            with pytest.raises(asyncio.CancelledError):
                await warmup
            assert await runner.unload()
            release.touch()
            result = await asyncio.wait_for(first, 3)
            assert isinstance(result, InferenceSucceeded), result
            assert result.value == (int(marker.read_text()), "first", "zh")

    asyncio.run(scenario())


def test_shared_reprepare_timeout_does_not_retry_or_report_ready(tmp_path):
    async def scenario():
        states = []
        async with startup_probe(tmp_path, startup_timeout_s=1.5, on_state_change=states.append) as probe:
            engine, runner, marker, _ = probe
            warmup = asyncio.create_task(runner.run(engine.warmup, timeout=None))
            await wait_for(marker.exists)
            result = await asyncio.wait_for(runner.run(partial(engine.translate, "first", "en"), timeout=0.2), 4)
            for outcome in (await warmup, result):
                assert isinstance(outcome, InferenceFailed), outcome
                assert isinstance(outcome.error, TimeoutError)
            assert len(loaded_pids(tmp_path)) == 2
            assert_reaped(tmp_path)
            await runner.unload()
        assert states == [True]

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_point", ["socket.socketpair", "multiprocessing.process.BaseProcess.start"])
def test_failed_process_start_does_not_report_recovery(tmp_path, monkeypatch, failure_point):
    def fail_start(*args):
        raise OSError("process start failed")

    async def scenario():
        states = []
        async with startup_probe(tmp_path, on_state_change=states.append) as (engine, runner, marker, release):
            with monkeypatch.context() as patch:
                patch.setattr(failure_point, fail_start)
                failure = await runner.run(engine.warmup, timeout=None)
            assert isinstance(failure, InferenceFailed)
            assert isinstance(failure.error, OSError)
            assert states == [True]
            retry = asyncio.create_task(runner.run(partial(engine.translate, "next", "en"), timeout=0.2))
            await wait_for(marker.exists)
            await asyncio.sleep(0.3)
            release.touch()
            recovered = await asyncio.wait_for(retry, 2)
            assert isinstance(recovered, InferenceSucceeded), recovered
            assert recovered.value[1:] == ("next", "en")
            assert states == [True, False]

    asyncio.run(scenario())


def test_later_waiter_cannot_reset_startup_budget(tmp_path):
    async def scenario():
        factory = partial(ProbeEngine, tmp_path, slow_start=True)
        engine = factory()
        runner = ProcessInferenceRunner(engine, factory, startup_timeout_s=2)
        started = asyncio.get_running_loop().time()
        try:
            result = await runner.run(engine.warmup, timeout=1)
            assert isinstance(result, InferenceTimedOut)
            await wait_for((tmp_path / "entered-startup").exists)
            result = await runner.run(engine.warmup, timeout=None)
            assert isinstance(result, InferenceFailed)
            assert isinstance(result.error, TimeoutError)
            assert asyncio.get_running_loop().time() - started < 2.8
            assert len(loaded_pids(tmp_path)) == 1
            assert_reaped(tmp_path)
        finally:
            await runner.aclose()

    asyncio.run(scenario())


def test_process_start_time_consumes_startup_budget(tmp_path, monkeypatch):
    from multiprocessing.process import BaseProcess

    start = BaseProcess.start

    def delayed_start(process):
        start(process)
        time.sleep(1)

    monkeypatch.setattr(BaseProcess, "start", delayed_start)

    async def scenario():
        factory = partial(ProbeEngine, tmp_path)
        engine = factory()
        runner = ProcessInferenceRunner(engine, factory, startup_timeout_s=0.5)
        try:
            result = await runner.run(engine.warmup, timeout=None)
            assert isinstance(result, InferenceFailed)
            assert isinstance(result.error, TimeoutError)
            assert_reaped(tmp_path)
        finally:
            await runner.aclose()

    asyncio.run(scenario())


def test_startup_error_reaps_generation_after_waiter_left(tmp_path):
    async def scenario():
        factory = partial(ProbeEngine, tmp_path, slow_start=True, fail_start=True)
        engine = factory()
        runner = ProcessInferenceRunner(engine, factory, startup_timeout_s=5)
        try:
            assert isinstance(await runner.run(engine.warmup, timeout=0.1), InferenceTimedOut)
            await wait_for((tmp_path / "entered-startup").exists)
            pid = int((tmp_path / "entered-startup").read_text())
            process = runner._generation.process

            def process_closed():
                try:
                    process.pid
                except ValueError:
                    return True
                return False

            (tmp_path / "release-startup").touch()
            await wait_for(process_closed)
            await wait_for(lambda: not psutil.pid_exists(pid))
        finally:
            await runner.aclose()
        assert_reaped(tmp_path)

    asyncio.run(scenario())


def test_close_waits_for_expired_startup_cleanup_without_spawning(tmp_path, monkeypatch):
    async def scenario():
        factory = partial(ProbeEngine, tmp_path, slow_start=True)
        engine = factory()
        runner = ProcessInferenceRunner(engine, factory, startup_timeout_s=1.5)
        dispose = runner._dispose
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(generation):
            entered.set()
            await release.wait()
            await dispose(generation)

        monkeypatch.setattr(runner, "_dispose", delayed)
        closing = later = None
        try:
            assert isinstance(await runner.run(engine.warmup, timeout=0.1), InferenceTimedOut)
            await asyncio.wait_for(entered.wait(), 4)
            later = asyncio.create_task(runner.run(engine.warmup, timeout=None))
            await asyncio.sleep(0)
            assert not later.done()
            assert len(loaded_pids(tmp_path)) == 1
            closing = asyncio.create_task(runner.aclose())
            await asyncio.sleep(0)
            assert not closing.done()
            release.set()
            await asyncio.wait_for(closing, 4)
            assert isinstance(await later, InferenceFailed)
            assert len(loaded_pids(tmp_path)) == 1
            assert_reaped(tmp_path)
        finally:
            release.set()
            await runner.aclose()
            await asyncio.gather(*(task for task in (closing, later) if task), return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("during_startup", [False, True])
@pytest.mark.parametrize("loop_factory", [None, asyncio.SelectorEventLoop])
def test_close_cancels_startup_or_active_hang_and_is_repeatable(tmp_path, during_startup, loop_factory):
    async def scenario():
        factory = partial(ProbeEngine, tmp_path, slow_start=during_startup)
        engine = factory()
        runner = ProcessInferenceRunner(engine, factory, startup_timeout_s=5)
        active = asyncio.create_task(runner.run(partial(engine.translate, "hang-stop", "en"), timeout=None))
        marker = "startup" if during_startup else "hang-stop"
        await wait_for((tmp_path / f"entered-{marker}").exists)
        waiting = asyncio.create_task(runner.run(partial(engine.translate, "queued", "zh"), timeout=None))
        await asyncio.gather(runner.aclose(), runner.aclose())
        results = await asyncio.gather(active, waiting)
        assert all(isinstance(r, InferenceFailed) for r in results), results
        await runner.aclose()
        stopped = await runner.run(partial(engine.translate, "after-close", "en"), timeout=None)
        assert isinstance(stopped, InferenceFailed)
        assert_reaped(tmp_path)

    asyncio.run(scenario(), loop_factory=loop_factory)


def test_repeated_cancellation_does_not_interrupt_process_collection(tmp_path, monkeypatch):
    async def scenario():
        engine, runner = await prepared(tmp_path)
        task = asyncio.create_task(runner.run(partial(engine.translate, "hang-stop", "en"), timeout=None))
        await wait_for((tmp_path / "entered-hang-stop").exists)
        dispose = runner._dispose
        entered = asyncio.Event()
        release = asyncio.Event()

        async def delayed(generation):
            entered.set()
            await release.wait()
            await dispose(generation)

        monkeypatch.setattr(runner, "_dispose", delayed)
        closing = asyncio.create_task(runner.aclose())
        await entered.wait()
        for _ in range(3):
            closing.cancel()
            await asyncio.sleep(0)
            assert not closing.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert_reaped(tmp_path)
        await runner.aclose()
        assert isinstance(await task, InferenceFailed)

    asyncio.run(scenario())


@pytest.mark.parametrize("operation,error_type", [
    ("timeout-error", TimeoutError), ("model-error", TranslationModelError), ("unpicklable", RuntimeError),
])
def test_model_failures_remain_failures_and_model_is_reused(tmp_path, operation, error_type):
    async def scenario():
        engine, runner = await prepared(tmp_path)
        try:
            for timeout in (None, 1):
                outcome = await runner.run(partial(engine.translate, operation, "en"), timeout=timeout)
                assert isinstance(outcome, InferenceFailed)
                assert isinstance(outcome.error, error_type)
            next_call = await runner.run(partial(engine.translate, "next", "zh"), timeout=1)
            assert isinstance(next_call, InferenceSucceeded)
            assert len(loaded_pids(tmp_path)) == 1
        finally:
            await runner.aclose()
        assert_reaped(tmp_path)

    asyncio.run(scenario())


def test_first_request_after_idle_child_exits_succeeds(tmp_path):
    async def scenario():
        engine, runner = await prepared(tmp_path)
        try:
            process = runner._generation.process
            process.kill()
            process.join(timeout=5)
            assert process.exitcode is not None

            result = await runner.run(partial(engine.translate, "next", "zh"), timeout=5)
            assert isinstance(result, InferenceSucceeded), result
            assert result.value[1:] == ("next", "zh")
        finally:
            await runner.aclose()
        assert_reaped(tmp_path)

    asyncio.run(scenario())


def test_child_crash_is_reaped_and_next_request_succeeds(tmp_path):
    async def scenario():
        engine, runner = await prepared(tmp_path)
        try:
            result = await runner.run(partial(engine.translate, "crash", "en"), timeout=2)
            assert isinstance(result, InferenceFailed)
            assert_reaped(tmp_path)
            result = await runner.run(partial(engine.translate, "next", "zh"), timeout=5)
            assert isinstance(result, InferenceSucceeded)
        finally:
            await runner.aclose()
        assert_reaped(tmp_path)

    asyncio.run(scenario())


def test_startup_failure_preserves_public_model_error(tmp_path):
    async def scenario():
        factory = partial(ProbeEngine, tmp_path, fail_start=True)
        engine = factory()
        runner = ProcessInferenceRunner(engine, factory, startup_timeout_s=5)
        try:
            result = await runner.run(engine.warmup, timeout=5)
            assert isinstance(result, InferenceFailed)
            assert isinstance(result.error, TranslationModelError)
            assert str(result.error) == "モデルを展開し直してください"
            assert_reaped(tmp_path)
        finally:
            await runner.aclose()

    asyncio.run(scenario())


def test_invalid_callable_or_factory_does_not_fall_back_to_threads(tmp_path):
    async def scenario():
        engine = ProbeEngine(tmp_path)
        runner = ProcessInferenceRunner(engine, lambda: engine, startup_timeout_s=5)
        other = ProbeEngine(tmp_path)
        forged = MethodType(lambda self: None, engine)
        forged.__func__.__name__ = "warmup"
        try:
            for operation in (lambda: "bad", other.warmup, forged,
                              partial(engine.translate, text="bad", lang="en")):
                result = await runner.run(operation, timeout=1)
                assert isinstance(result, InferenceFailed)
                assert isinstance(result.error, ValueError)
            result = await runner.run(engine.warmup, timeout=1)
            assert isinstance(result, InferenceFailed)
            assert not loaded_pids(tmp_path)
        finally:
            await runner.aclose()

    asyncio.run(scenario())


def test_create_app_uses_processes_for_uninjected_fake_engines():
    from server.main import create_app
    from server.publication import Publication
    from tests.helpers import make_ws_test_config

    async def scenario():
        config = make_ws_test_config()
        config.asr.engine = "fake"
        config.mt.engine = "fake"
        pipeline = create_app(config, Publication(config.server)).state.pipeline
        assert isinstance(pipeline._asr_runner, ProcessInferenceRunner)
        assert isinstance(pipeline.captions._mt_runner, ProcessInferenceRunner)
        config.asr.engine = "changed-after-build"
        config.mt.engine = "changed-after-build"
        try:
            await pipeline.start()
            await asyncio.wait_for(pipeline._warmup_task, 5)
            assert pipeline.ready
            pids = [runner._generation.process.pid
                    for runner in (pipeline._asr_runner, pipeline.captions._mt_runner)]
            assert len(set(pids)) == 2
            assert all(pid != os.getpid() and psutil.pid_exists(pid) for pid in pids)
        finally:
            await pipeline.stop()
        assert not any(psutil.pid_exists(pid) for pid in pids)

    asyncio.run(scenario())


def test_explicit_engine_injection_preserves_local_runner():
    from server.asr.fake_engine import FakeASREngine
    from server.inference import InferenceRunner
    from server.main import create_app
    from server.publication import Publication
    from tests.helpers import make_ws_test_config

    async def scenario():
        config = make_ws_test_config()
        config.asr.engine = "fake"
        config.mt.engine = "fake"
        pipeline = create_app(config, Publication(config.server), asr_engine=FakeASREngine()).state.pipeline
        assert isinstance(pipeline._asr_runner, InferenceRunner)
        assert isinstance(pipeline.captions._mt_runner, ProcessInferenceRunner)
        await pipeline.stop()

    asyncio.run(scenario())
