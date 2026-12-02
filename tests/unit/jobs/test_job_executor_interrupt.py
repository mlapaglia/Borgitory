"""
Tests for JobExecutor.interrupt_running_processes, with real processes
"""

import asyncio
import signal
import sys
from typing import Any, AsyncGenerator, Dict, List, Optional

import pytest
import pytest_asyncio

from borgitory.services.jobs.job_executor import JobExecutor

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Sends POSIX signals to child processes"
)

# Exits 0 on SIGINT, the way borg exits cleanly after a checkpoint
EXITS_ON_SIGINT = (
    "import signal, sys, time\n"
    "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\n"
    "print('ready', flush=True)\n"
    "time.sleep(60)\n"
)
IGNORES_SIGINT_AND_SIGTERM = (
    "import signal, time\n"
    "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "print('ready', flush=True)\n"
    "time.sleep(60)\n"
)
IGNORES_SIGINT = (
    "import signal, time\n"
    "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
    "print('ready', flush=True)\n"
    "time.sleep(60)\n"
)


# Processes the tests start, so none outlives a failing test
_children: List[asyncio.subprocess.Process] = []


class SubprocessCommandExecutor:
    async def create_subprocess(
        self,
        command: List[str],
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[str] = None,
        stdout: Any = None,
        stderr: Any = None,
        stdin: Any = None,
    ) -> asyncio.subprocess.Process:
        process = await asyncio.create_subprocess_exec(
            *command, stdout=stdout, stderr=stderr, stdin=stdin, env=env, cwd=cwd
        )
        _children.append(process)
        return process


@pytest_asyncio.fixture(autouse=True)
async def reap_children() -> AsyncGenerator[None, None]:
    yield
    for process in _children:
        if process.returncode is None:
            process.kill()
            await process.wait()
    _children.clear()


@pytest.fixture
def executor() -> JobExecutor:
    return JobExecutor(command_executor=SubprocessCommandExecutor())  # type: ignore[arg-type]


async def _start(executor: JobExecutor, script: str) -> asyncio.subprocess.Process:
    process = await executor.start_process([sys.executable, "-c", script])
    assert process.stdout is not None
    assert await process.stdout.readline() == b"ready\n"
    return process


async def test_no_running_processes(executor: JobExecutor) -> None:
    assert await executor.interrupt_running_processes(timeout=1) == 0


async def test_running_process_gets_sigint(executor: JobExecutor) -> None:
    process = await _start(executor, EXITS_ON_SIGINT)

    interrupted = await executor.interrupt_running_processes(timeout=10)

    assert interrupted == 1
    assert process.returncode == 0


async def test_process_still_running_after_timeout_is_terminated(
    executor: JobExecutor,
) -> None:
    # Like borg in the middle of a large file: it only stops at the end of it
    process = await _start(executor, IGNORES_SIGINT)

    await executor.interrupt_running_processes(timeout=0.5)

    assert process.returncode == -signal.SIGTERM


async def test_process_ignoring_sigterm_is_killed(
    executor: JobExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("borgitory.services.jobs.job_executor.TERMINATE_TIMEOUT", 0.5)
    process = await _start(executor, IGNORES_SIGINT_AND_SIGTERM)

    await executor.interrupt_running_processes(timeout=0.5)

    assert process.returncode == -signal.SIGKILL


async def test_finished_processes_are_not_signalled(executor: JobExecutor) -> None:
    process = await executor.start_process([sys.executable, "-c", "pass"])
    result = await executor.monitor_process_output(process)
    assert result.return_code == 0

    assert await executor.interrupt_running_processes(timeout=1) == 0


async def test_monitored_process_reports_interrupt(executor: JobExecutor) -> None:
    process = await _start(executor, EXITS_ON_SIGINT)
    monitor = asyncio.create_task(executor.monitor_process_output(process))

    await executor.interrupt_running_processes(timeout=10)
    result = await asyncio.wait_for(monitor, timeout=5)

    assert result.return_code == 0


async def test_no_process_starts_after_interrupt(executor: JobExecutor) -> None:
    await executor.interrupt_running_processes(timeout=1)

    with pytest.raises(RuntimeError, match="shutting down"):
        await executor.start_process([sys.executable, "-c", "pass"])


# Exits 0 a moment after the first SIGINT, like borg writing a checkpoint, and
# 3 on a second SIGINT, which would interrupt that checkpoint
COUNTS_SIGINT = (
    "import signal, sys, time\n"
    "count = 0\n"
    "def handler(*_):\n"
    "    global count\n"
    "    count += 1\n"
    "    if count > 1:\n"
    "        sys.exit(3)\n"
    "signal.signal(signal.SIGINT, handler)\n"
    "print('ready', flush=True)\n"
    "while count == 0:\n"
    "    time.sleep(0.01)\n"
    "time.sleep(0.5)\n"
    "sys.exit(0)\n"
)


class SlowCommandExecutor(SubprocessCommandExecutor):
    """Creates its first process only once allowed to, like a slow process start,
    and hands it over once it has set up its signal handlers; creates any others
    straight away"""

    def __init__(self) -> None:
        self.creating = asyncio.Event()
        self.finish_creating = asyncio.Event()

    async def create_subprocess(self, *args: Any, **kwargs: Any) -> Any:
        if self.creating.is_set():
            return await super().create_subprocess(*args, **kwargs)
        self.creating.set()
        await self.finish_creating.wait()
        process = await super().create_subprocess(*args, **kwargs)
        assert process.stdout is not None
        assert await process.stdout.readline() == b"ready\n"
        return process


async def _start_slowly(
    script: str,
) -> "tuple[JobExecutor, SlowCommandExecutor, asyncio.Task[Any]]":
    command_executor = SlowCommandExecutor()
    executor = JobExecutor(command_executor=command_executor)  # type: ignore[arg-type]
    starting = asyncio.create_task(
        executor.start_process([sys.executable, "-c", script])
    )
    await command_executor.creating.wait()
    return executor, command_executor, starting


async def test_running_process_is_not_held_up_by_one_being_created() -> None:
    executor, command_executor, starting = await _start_slowly(EXITS_ON_SIGINT)
    running = await _start(executor, EXITS_ON_SIGINT)

    interrupting = asyncio.create_task(executor.interrupt_running_processes(timeout=5))
    # Interrupted right away, without waiting for the other to be created
    await asyncio.wait_for(running.wait(), timeout=2)
    assert not interrupting.done()

    command_executor.finish_creating.set()
    late = await starting

    # The shutdown also waited for the process that was being created
    assert await asyncio.wait_for(interrupting, timeout=5) == 2
    assert late.returncode == 0


async def test_late_process_that_does_not_stop_is_terminated() -> None:
    executor, command_executor, starting = await _start_slowly(IGNORES_SIGINT)

    interrupting = asyncio.create_task(
        executor.interrupt_running_processes(timeout=0.3)
    )
    # Created after the time for stopping on SIGINT is up
    await asyncio.sleep(0.5)
    command_executor.finish_creating.set()
    late = await starting

    assert await asyncio.wait_for(interrupting, timeout=10) == 1
    assert late.returncode == -signal.SIGTERM


async def test_late_process_is_interrupted_only_once() -> None:
    executor, command_executor, starting = await _start_slowly(COUNTS_SIGINT)
    running = await _start(executor, COUNTS_SIGINT)

    interrupting = asyncio.create_task(executor.interrupt_running_processes(timeout=5))
    await asyncio.sleep(0.1)
    command_executor.finish_creating.set()
    late = await starting
    await asyncio.wait_for(interrupting, timeout=10)

    assert running.returncode == 0
    assert late.returncode == 0


async def test_late_process_ignoring_sigint_and_sigterm_is_killed_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("borgitory.services.jobs.job_executor.TERMINATE_TIMEOUT", 0.3)
    monkeypatch.setattr("borgitory.services.jobs.job_executor.KILL_TIMEOUT", 0.3)
    executor, command_executor, starting = await _start_slowly(
        IGNORES_SIGINT_AND_SIGTERM
    )

    interrupting = asyncio.create_task(
        executor.interrupt_running_processes(timeout=0.2)
    )
    # Created after the others were terminated, before they were killed
    await asyncio.sleep(0.35)
    command_executor.finish_creating.set()
    late = await starting

    # Killed at the shared deadline, before the shutdown stops waiting
    assert await asyncio.wait_for(interrupting, timeout=5) == 1
    assert late.returncode == -signal.SIGKILL


async def test_process_created_after_shutdown_is_killed_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("borgitory.services.jobs.job_executor.TERMINATE_TIMEOUT", 0.1)
    monkeypatch.setattr("borgitory.services.jobs.job_executor.KILL_TIMEOUT", 0.1)
    executor, command_executor, starting = await _start_slowly(
        IGNORES_SIGINT_AND_SIGTERM
    )

    interrupting = asyncio.create_task(
        executor.interrupt_running_processes(timeout=0.1)
    )
    await asyncio.sleep(0.5)
    command_executor.finish_creating.set()
    late = await starting

    # The kill is sent as it registers, not left to a task that may never run
    await asyncio.wait_for(late.wait(), timeout=2)
    assert late.returncode == -signal.SIGKILL
    await interrupting
