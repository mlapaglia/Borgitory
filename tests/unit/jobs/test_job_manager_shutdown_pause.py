"""
Tests for pausing active jobs when the job manager shuts down
"""

import asyncio
import uuid
from typing import Dict, List
from unittest.mock import AsyncMock, Mock

import pytest

from borgitory.models.job_results import JobStatusEnum
from borgitory.protocols.job_protocols import TaskDefinition
from borgitory.services.jobs.job_manager import (
    JobManager,
    PAUSED_TASK_MESSAGE,
    _remaining_task_definitions,
)
from borgitory.services.jobs.job_manager_factory import JobManagerFactory
from borgitory.services.jobs.job_models import (
    BorgJob,
    BorgJobTask,
    JobManagerConfig,
    TaskStatusEnum,
    TaskTypeEnum,
)
from borgitory.utils.datetime_utils import now_utc


def _definitions() -> List[TaskDefinition]:
    return [
        TaskDefinition(
            type=TaskTypeEnum.HOOK,
            name="Pre-job hooks",
            parameters={"hook_type": "pre", "hooks": '[{"name": "dump"}]'},
        ),
        TaskDefinition(
            type=TaskTypeEnum.BACKUP,
            name="Backup repo",
            parameters={
                "source_paths": ["/data"],
                "compression": "zstd",
                "patterns": ["+/data/keep"],
            },
        ),
        TaskDefinition(
            type=TaskTypeEnum.PRUNE,
            name="Prune repo",
            parameters={"keep_daily": 7},
        ),
        TaskDefinition(
            type=TaskTypeEnum.HOOK,
            name="Post-job hooks",
            parameters={"hook_type": "post", "hooks": '[{"name": "restart"}]'},
        ),
        TaskDefinition(
            type=TaskTypeEnum.NOTIFICATION,
            name="Notify",
            parameters={"config_id": 3},
        ),
    ]


def _job_with_statuses(statuses: List[TaskStatusEnum]) -> BorgJob:
    definitions = _definitions()
    tasks = [
        BorgJobTask(
            task_type=definition.type,
            task_name=definition.name,
            status=status,
            parameters={"type": definition.type, **definition.parameters},
        )
        for definition, status in zip(definitions, statuses, strict=False)
    ]
    return BorgJob(
        id=uuid.uuid4(),
        status=JobStatusEnum.RUNNING,
        started_at=now_utc(),
        job_type="composite",
        tasks=tasks,
        repository_id=1,
        task_definitions=[definition.to_dict() for definition in definitions],
    )


def _names(definitions: List[Dict[str, object]]) -> List[object]:
    return [definition["name"] for definition in definitions]


class TestTaskDefinitionSerialization:
    def test_round_trip(self) -> None:
        definition = TaskDefinition(
            type=TaskTypeEnum.BACKUP,
            name="Backup repo",
            parameters={"source_paths": ["/a", "/b"], "dry_run": False},
            priority=2,
            timeout=60,
        )

        restored = TaskDefinition.from_dict(definition.to_dict())

        assert restored == definition
        assert restored.type is TaskTypeEnum.BACKUP

    def test_to_dict_is_plain_json(self) -> None:
        serialized = TaskDefinition(
            type=TaskTypeEnum.PRUNE, name="Prune", parameters={}
        ).to_dict()

        assert serialized["type"] == "prune"
        assert type(serialized["type"]) is str


class TestRemainingTaskDefinitions:
    def test_interrupted_backup_resumes_with_pre_hooks_and_remaining_tasks(
        self,
    ) -> None:
        job = _job_with_statuses(
            [
                TaskStatusEnum.COMPLETED,
                TaskStatusEnum.RUNNING,
                TaskStatusEnum.PENDING,
                TaskStatusEnum.PENDING,
                TaskStatusEnum.PENDING,
            ]
        )

        remaining = _remaining_task_definitions(job)

        assert remaining is not None
        assert _names(remaining) == [
            "Pre-job hooks",
            "Backup repo",
            "Prune repo",
            "Post-job hooks",
            "Notify",
        ]
        # The stored definitions, not the task parameters mutated during the run
        assert remaining[1]["parameters"] == {
            "source_paths": ["/data"],
            "compression": "zstd",
            "patterns": ["+/data/keep"],
        }

    def test_completed_work_is_not_repeated(self) -> None:
        job = _job_with_statuses(
            [
                TaskStatusEnum.COMPLETED,
                TaskStatusEnum.COMPLETED,
                TaskStatusEnum.RUNNING,
                TaskStatusEnum.PENDING,
                TaskStatusEnum.PENDING,
            ]
        )

        remaining = _remaining_task_definitions(job)

        assert remaining is not None
        assert _names(remaining) == [
            "Pre-job hooks",
            "Prune repo",
            "Post-job hooks",
            "Notify",
        ]

    def test_pre_hooks_do_not_run_again_when_only_wrap_up_remains(self) -> None:
        job = _job_with_statuses(
            [
                TaskStatusEnum.COMPLETED,
                TaskStatusEnum.COMPLETED,
                TaskStatusEnum.COMPLETED,
                TaskStatusEnum.RUNNING,
                TaskStatusEnum.PENDING,
            ]
        )

        remaining = _remaining_task_definitions(job)

        assert remaining is not None
        assert _names(remaining) == ["Post-job hooks", "Notify"]

    def test_job_not_started_resumes_everything(self) -> None:
        job = _job_with_statuses([TaskStatusEnum.PENDING] * 5)
        job.status = JobStatusEnum.PENDING

        remaining = _remaining_task_definitions(job)

        assert remaining is not None
        assert len(remaining) == 5

    def test_job_with_failed_task_is_not_resumed(self) -> None:
        job = _job_with_statuses(
            [
                TaskStatusEnum.COMPLETED,
                TaskStatusEnum.COMPLETED,
                TaskStatusEnum.FAILED,
                TaskStatusEnum.RUNNING,
                TaskStatusEnum.PENDING,
            ]
        )

        assert _remaining_task_definitions(job) is None

    def test_finished_job_has_nothing_to_resume(self) -> None:
        job = _job_with_statuses([TaskStatusEnum.COMPLETED] * 5)

        assert _remaining_task_definitions(job) is None

    def test_job_without_definitions_is_not_resumed(self) -> None:
        job = _job_with_statuses([TaskStatusEnum.RUNNING] + [TaskStatusEnum.PENDING])
        job.task_definitions = []

        assert _remaining_task_definitions(job) is None


class TestShutdownPausesJobs:
    @pytest.fixture
    def job_manager(self) -> JobManager:
        deps = JobManagerFactory.create_for_testing()
        manager = JobManager(
            config=JobManagerConfig(shutdown_timeout=1.0), dependencies=deps
        )
        return manager

    async def test_running_backup_is_interrupted_and_paused(
        self, job_manager: JobManager
    ) -> None:
        borg_interrupted = asyncio.Event()
        backup_started = asyncio.Event()

        async def run_backup(job: BorgJob, task: BorgJobTask) -> bool:
            backup_started.set()
            await borg_interrupted.wait()
            # What borg does on SIGINT: checkpoint, release the lock, exit 2
            task.status = TaskStatusEnum.FAILED
            task.return_code = 2
            task.error = "Backup failed with return code 2: Got Ctrl-C / SIGINT."
            return False

        async def interrupt(timeout: float = 30.0) -> int:
            borg_interrupted.set()
            return 1

        prune = AsyncMock()
        notify = AsyncMock()
        interrupt_processes = AsyncMock(side_effect=interrupt)
        save_job_tasks = AsyncMock()
        mark_job_paused = AsyncMock(return_value=True)
        update_job_status = AsyncMock(return_value=True)
        job_manager.backup_executor.execute_backup_task = run_backup  # type: ignore[method-assign,assignment]
        job_manager.prune_executor.execute_prune_task = prune  # type: ignore[method-assign]
        job_manager.notification_executor.execute_notification_task = notify  # type: ignore[method-assign]
        job_manager.executor.interrupt_running_processes = interrupt_processes  # type: ignore[method-assign]
        db = job_manager.database_manager
        db.save_job_tasks = save_job_tasks  # type: ignore[method-assign]
        db.mark_job_paused = mark_job_paused  # type: ignore[method-assign]
        db.update_job_status = update_job_status  # type: ignore[method-assign]

        definitions = [d for d in _definitions() if d.type != TaskTypeEnum.HOOK]
        job_id = await job_manager.create_composite_job(
            job_type="Scheduled Backup",
            task_definitions=definitions,
            repository=Mock(id=1),
            cloud_sync_config_id=None,
        )
        job = job_manager.jobs[job_id]
        await asyncio.wait_for(backup_started.wait(), timeout=2)

        await job_manager.shutdown()

        # The pause and the tasks to resume are saved, and borg is interrupted
        mark_job_paused.assert_awaited_once()
        assert mark_job_paused.await_args is not None
        paused_id, resume_tasks = mark_job_paused.await_args.args
        assert paused_id == job_id
        assert _names(resume_tasks) == ["Backup repo", "Prune repo", "Notify"]
        interrupt_processes.assert_awaited_once_with(timeout=1.0)

        # The job stops where it was: no further tasks, no failure, no notification
        assert job.status == JobStatusEnum.PAUSED
        assert job.tasks[0].status == TaskStatusEnum.STOPPED
        assert job.tasks[0].error == PAUSED_TASK_MESSAGE
        assert job.tasks[1].status == TaskStatusEnum.PENDING
        assert job.tasks[2].status == TaskStatusEnum.PENDING
        prune.assert_not_called()
        notify.assert_not_called()
        for call in update_job_status.await_args_list:
            assert call.args[1] not in (
                JobStatusEnum.FAILED,
                JobStatusEnum.COMPLETED,
                JobStatusEnum.CANCELLED,
            )

        # How the interrupted task ended is recorded
        assert save_job_tasks.await_args is not None
        saved_tasks = save_job_tasks.await_args.args[1]
        assert saved_tasks[0].status == TaskStatusEnum.STOPPED

    async def test_finished_jobs_are_left_alone(self, job_manager: JobManager) -> None:
        job = _job_with_statuses([TaskStatusEnum.COMPLETED] * 5)
        job.status = JobStatusEnum.COMPLETED
        job_manager.jobs[job.id] = job
        interrupt_processes = AsyncMock()
        mark_job_paused = AsyncMock()
        job_manager.executor.interrupt_running_processes = interrupt_processes  # type: ignore[method-assign]
        job_manager.database_manager.mark_job_paused = mark_job_paused  # type: ignore[method-assign]

        await job_manager.shutdown()

        mark_job_paused.assert_not_called()
        interrupt_processes.assert_not_called()
        assert job.status == JobStatusEnum.COMPLETED

    async def test_paused_job_does_not_start(self, job_manager: JobManager) -> None:
        job = _job_with_statuses([TaskStatusEnum.PENDING] * 5)
        job.status = JobStatusEnum.PAUSED
        run_backup = AsyncMock()
        job_manager.backup_executor.execute_backup_task = run_backup  # type: ignore[method-assign]

        await job_manager._execute_composite_job(job)

        run_backup.assert_not_called()
        assert job.status == JobStatusEnum.PAUSED


class TestSavedPauses:
    @pytest.fixture
    def job_manager(self) -> JobManager:
        deps = JobManagerFactory.create_for_testing()
        return JobManager(
            config=JobManagerConfig(shutdown_timeout=1.0), dependencies=deps
        )

    async def test_task_finishing_during_pause_is_not_resumed(
        self, job_manager: JobManager
    ) -> None:
        job = _job_with_statuses(
            [
                TaskStatusEnum.COMPLETED,
                TaskStatusEnum.RUNNING,
                TaskStatusEnum.PENDING,
                TaskStatusEnum.PENDING,
                TaskStatusEnum.PENDING,
            ]
        )
        job_manager.jobs[job.id] = job

        async def backup_finishes_while_saving(
            job_id: uuid.UUID, resume_tasks: object
        ) -> bool:
            job.tasks[1].status = TaskStatusEnum.COMPLETED
            return True

        mark_job_paused = AsyncMock(side_effect=backup_finishes_while_saving)
        job_manager.database_manager.mark_job_paused = mark_job_paused  # type: ignore[method-assign]

        await job_manager.shutdown()

        assert mark_job_paused.await_count == 2
        first, second = mark_job_paused.await_args_list
        assert "Backup repo" in _names(first.args[1])
        assert _names(second.args[1]) == [
            "Pre-job hooks",
            "Prune repo",
            "Post-job hooks",
            "Notify",
        ]

    async def test_job_finishing_during_pause_is_completed(
        self, job_manager: JobManager
    ) -> None:
        job = _job_with_statuses(
            [TaskStatusEnum.COMPLETED] * 4 + [TaskStatusEnum.RUNNING]
        )
        job_manager.jobs[job.id] = job

        async def notification_finishes_while_saving(
            job_id: uuid.UUID, resume_tasks: object
        ) -> bool:
            job.tasks[4].status = TaskStatusEnum.COMPLETED
            return True

        mark_job_paused = AsyncMock(side_effect=notification_finishes_while_saving)
        update_job_status = AsyncMock(return_value=True)
        job_manager.database_manager.mark_job_paused = mark_job_paused  # type: ignore[method-assign]
        job_manager.database_manager.update_job_status = update_job_status  # type: ignore[method-assign]

        await job_manager.shutdown()

        mark_job_paused.assert_awaited_once()
        assert update_job_status.await_args is not None
        assert update_job_status.await_args.args[:2] == (
            job.id,
            JobStatusEnum.COMPLETED,
        )
        assert job.status == JobStatusEnum.COMPLETED

    async def test_slow_pause_save_does_not_delay_interrupt(
        self, job_manager: JobManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "borgitory.services.jobs.job_manager.PAUSE_SAVE_TIMEOUT", 0.1
        )
        job = _job_with_statuses(
            [TaskStatusEnum.RUNNING] + [TaskStatusEnum.PENDING] * 4
        )
        job_manager.jobs[job.id] = job

        async def database_locked(job_id: uuid.UUID, resume_tasks: object) -> bool:
            await asyncio.Event().wait()
            return True

        interrupt_processes = AsyncMock(return_value=1)
        job_manager.database_manager.mark_job_paused = AsyncMock(  # type: ignore[method-assign]
            side_effect=database_locked
        )
        job_manager.executor.interrupt_running_processes = interrupt_processes  # type: ignore[method-assign]

        await asyncio.wait_for(job_manager.shutdown(), timeout=5)

        interrupt_processes.assert_awaited_once_with(timeout=1.0)
        assert job.status == JobStatusEnum.PAUSED
