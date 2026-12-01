"""
Tests for JobExecutor.interrupt_running_processes, with real processes
"""

import asyncio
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


async def test_process_ignoring_sigint_is_killed_after_timeout(
    executor: JobExecutor,
) -> None:
    process = await _start(executor, IGNORES_SIGINT)

    await executor.interrupt_running_processes(timeout=0.5)

    assert process.returncode is not None
    assert process.returncode != 0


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
