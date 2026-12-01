"""
Tests for JobExecutor.interrupt_running_processes, with real processes
"""

import asyncio
import signal
import sys
from typing import Any, Dict, List, Optional

import pytest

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
        return await asyncio.create_subprocess_exec(
            *command, stdout=stdout, stderr=stderr, stdin=stdin, env=env, cwd=cwd
        )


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


class SlowCommandExecutor(SubprocessCommandExecutor):
    """Creates processes only once allowed to, like a slow process start"""

    def __init__(self) -> None:
        self.creating = asyncio.Event()
        self.finish_creating = asyncio.Event()

    async def create_subprocess(self, *args: Any, **kwargs: Any) -> Any:
        self.creating.set()
        await self.finish_creating.wait()
        return await super().create_subprocess(*args, **kwargs)


async def test_process_being_created_is_interrupted_with_the_others() -> None:
    command_executor = SlowCommandExecutor()
    executor = JobExecutor(command_executor=command_executor)  # type: ignore[arg-type]
    starting = asyncio.create_task(
        executor.start_process([sys.executable, "-c", EXITS_ON_SIGINT])
    )
    await command_executor.creating.wait()

    interrupting = asyncio.create_task(executor.interrupt_running_processes(timeout=2))
    await asyncio.sleep(0.2)
    assert not interrupting.done()
    command_executor.finish_creating.set()
    process = await starting

    # Waited for and interrupted with the others, so the shutdown also waits for
    # it to exit and escalates if it does not
    assert await interrupting == 1
    assert process.returncode is not None


async def test_process_created_after_the_timeout_still_gets_sigint() -> None:
    command_executor = SlowCommandExecutor()
    executor = JobExecutor(command_executor=command_executor)  # type: ignore[arg-type]
    starting = asyncio.create_task(
        executor.start_process([sys.executable, "-c", EXITS_ON_SIGINT])
    )
    await command_executor.creating.wait()

    assert await executor.interrupt_running_processes(timeout=0.2) == 0
    command_executor.finish_creating.set()
    process = await starting

    # Interrupted as soon as it started, so it exits instead of sleeping for a minute
    await asyncio.wait_for(process.wait(), timeout=10)
    assert process.returncode is not None
