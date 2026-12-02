"""
Tests for RecoveryService against a real database: closing out interrupted
jobs, releasing their repository locks, and resuming jobs paused by a shutdown
"""

import uuid
from typing import AsyncGenerator, List, Optional
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from borgitory.models.database import Base, Job, JobTask, Repository, StringUUID
from borgitory.models.job_results import JobStatusEnum
from borgitory.protocols.job_protocols import TaskDefinition
from borgitory.services.jobs.job_models import (
    JobNotSavedError,
    PAUSED_TASK_MESSAGE,
    TaskStatusEnum,
    TaskTypeEnum,
)
from borgitory.services.recovery_service import RecoveryService
from borgitory.utils.datetime_utils import now_utc

BACKUP = TaskDefinition(
    type=TaskTypeEnum.BACKUP,
    name="Backup offsite",
    parameters={"source_paths": ["/data"], "compression": "zstd"},
)
NOTIFY = TaskDefinition(
    type=TaskTypeEnum.NOTIFICATION, name="Notify", parameters={"config_id": 2}
)


@pytest_asyncio.fixture
async def session_maker() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def job_manager() -> Mock:
    manager = Mock()
    manager.create_composite_job = AsyncMock(return_value=uuid.uuid4())
    return manager


def _service(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Optional[Mock]
) -> RecoveryService:
    return RecoveryService(
        command_executor=Mock(),
        session_maker=session_maker,
        job_manager=job_manager,
    )


async def _add_repository(
    session_maker: async_sessionmaker[AsyncSession], name: str = "offsite"
) -> int:
    async with session_maker() as db:
        repository = Repository()
        repository.name = name
        repository.path = f"/repos/{name}"
        repository.encrypted_passphrase = "encrypted"
        db.add(repository)
        await db.commit()
        return repository.id


async def _add_job(
    session_maker: async_sessionmaker[AsyncSession],
    repository_id: int,
    status: str,
    job_type: str = "Scheduled Backup",
    resume_tasks: Optional[List[TaskDefinition]] = None,
    task_statuses: Optional[List[str]] = None,
) -> uuid.UUID:
    job_id = uuid.uuid4()
    async with session_maker() as db:
        job = Job()
        job.id = StringUUID(job_id.hex)
        job.repository_id = repository_id
        job.type = job_type
        job.status = status
        job.started_at = now_utc()
        job.job_type = "composite"
        job.cloud_sync_config_id = None
        job.resume_tasks = (
            [definition.to_dict() for definition in resume_tasks]
            if resume_tasks
            else None
        )
        db.add(job)
        for order, task_status in enumerate(task_statuses or []):
            task = JobTask()
            task.job_id = job.id
            task.task_type = "backup"
            task.task_name = f"task {order}"
            task.status = task_status
            task.task_order = order
            db.add(task)
        await db.commit()
    return job_id


async def _job(
    session_maker: async_sessionmaker[AsyncSession], job_id: uuid.UUID
) -> Job:
    async with session_maker() as db:
        result = await db.execute(select(Job).where(Job.id == job_id))
        return result.scalar_one()


async def _tasks(
    session_maker: async_sessionmaker[AsyncSession], job_id: uuid.UUID
) -> List[JobTask]:
    async with session_maker() as db:
        result = await db.execute(
            select(JobTask).where(JobTask.job_id == job_id).order_by(JobTask.task_order)
        )
        return list(result.scalars().all())


async def test_paused_job_is_resumed_after_releasing_lock(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Mock
) -> None:
    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(
        session_maker,
        repository_id,
        JobStatusEnum.PAUSED,
        resume_tasks=[BACKUP, NOTIFY],
        task_statuses=[TaskStatusEnum.STOPPED, TaskStatusEnum.PENDING],
    )
    service = _service(session_maker, job_manager)

    calls: List[str] = []

    async def release(repository: Repository) -> None:
        calls.append("release")

    async def resume(**kwargs: object) -> uuid.UUID:
        calls.append("resume")
        return uuid.uuid4()

    job_manager.create_composite_job.side_effect = resume
    with patch.object(service, "_release_repository_lock", side_effect=release):
        await service.recover_stale_jobs()

    assert calls == ["release", "resume"]
    kwargs = job_manager.create_composite_job.await_args.kwargs
    assert kwargs["job_type"] == "Scheduled Backup"
    assert kwargs["task_definitions"] == [BACKUP, NOTIFY]
    assert kwargs["repository"].id == repository_id
    assert kwargs["cloud_sync_config_id"] is None

    job = await _job(session_maker, job_id)
    assert job.status == JobStatusEnum.STOPPED
    assert job.error is not None and "resumed" in job.error
    assert job.finished_at is not None
    assert job.resume_tasks is None

    tasks = await _tasks(session_maker, job_id)
    assert tasks[0].status == TaskStatusEnum.STOPPED
    assert tasks[1].status == TaskStatusEnum.SKIPPED


async def test_crashed_job_fails_and_releases_lock_whatever_its_type(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Mock
) -> None:
    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(
        session_maker,
        repository_id,
        JobStatusEnum.RUNNING,
        job_type="Prune",
        task_statuses=[TaskStatusEnum.RUNNING, TaskStatusEnum.PENDING],
    )
    service = _service(session_maker, job_manager)

    with patch.object(
        service, "_release_repository_lock", new_callable=AsyncMock
    ) as release:
        await service.recover_stale_jobs()

    release.assert_awaited_once()
    assert release.await_args is not None
    assert release.await_args.args[0].id == repository_id
    job_manager.create_composite_job.assert_not_called()

    job = await _job(session_maker, job_id)
    assert job.status == JobStatusEnum.FAILED
    assert job.error is not None and "cancelled on startup" in job.error
    assert [t.status for t in await _tasks(session_maker, job_id)] == [
        TaskStatusEnum.FAILED,
        TaskStatusEnum.FAILED,
    ]


async def test_lock_is_released_once_per_repository(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Mock
) -> None:
    first = await _add_repository(session_maker, "first")
    second = await _add_repository(session_maker, "second")
    await _add_job(session_maker, first, JobStatusEnum.RUNNING)
    await _add_job(session_maker, first, JobStatusEnum.PENDING)
    await _add_job(session_maker, second, JobStatusEnum.QUEUED)
    await _add_job(session_maker, second, JobStatusEnum.COMPLETED)
    service = _service(session_maker, job_manager)

    with patch.object(
        service, "_release_repository_lock", new_callable=AsyncMock
    ) as release:
        await service.recover_stale_jobs()

    released = sorted(call.args[0].id for call in release.await_args_list)
    assert released == [first, second]


async def test_paused_job_without_tasks_to_resume_fails(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Mock
) -> None:
    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(session_maker, repository_id, JobStatusEnum.PAUSED)
    service = _service(session_maker, job_manager)

    with patch.object(service, "_release_repository_lock", new_callable=AsyncMock):
        await service.recover_stale_jobs()

    job_manager.create_composite_job.assert_not_called()
    assert (await _job(session_maker, job_id)).status == JobStatusEnum.FAILED


async def test_paused_job_fails_without_job_manager(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(
        session_maker, repository_id, JobStatusEnum.PAUSED, resume_tasks=[BACKUP]
    )
    service = _service(session_maker, None)

    with patch.object(service, "_release_repository_lock", new_callable=AsyncMock):
        await service.recover_stale_jobs()

    assert (await _job(session_maker, job_id)).status == JobStatusEnum.FAILED


async def test_job_that_cannot_be_resumed_is_marked_failed(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Mock
) -> None:
    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(
        session_maker, repository_id, JobStatusEnum.PAUSED, resume_tasks=[BACKUP]
    )
    job_manager.create_composite_job.side_effect = RuntimeError("queue is closed")
    service = _service(session_maker, job_manager)

    with patch.object(service, "_release_repository_lock", new_callable=AsyncMock):
        await service.recover_stale_jobs()

    job = await _job(session_maker, job_id)
    assert job.status == JobStatusEnum.FAILED
    assert job.error is not None and "queue is closed" in job.error


async def test_finished_jobs_are_untouched(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Mock
) -> None:
    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(session_maker, repository_id, JobStatusEnum.COMPLETED)
    service = _service(session_maker, job_manager)

    with patch.object(
        service, "_release_repository_lock", new_callable=AsyncMock
    ) as release:
        await service.recover_stale_jobs()

    release.assert_not_called()
    assert (await _job(session_maker, job_id)).status == JobStatusEnum.COMPLETED


async def test_pause_saved_by_job_manager_round_trips_to_resume(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Mock
) -> None:
    from borgitory.services.jobs.job_database_manager import JobDatabaseManager

    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(session_maker, repository_id, JobStatusEnum.RUNNING)

    saved = await JobDatabaseManager(session_maker).mark_job_paused(
        job_id, [BACKUP.to_dict(), NOTIFY.to_dict()]
    )
    assert saved is True
    paused = await _job(session_maker, job_id)
    assert paused.status == JobStatusEnum.PAUSED

    service = _service(session_maker, job_manager)
    with patch.object(service, "_release_repository_lock", new_callable=AsyncMock):
        await service.recover_stale_jobs()

    assert job_manager.create_composite_job.await_args.kwargs["task_definitions"] == [
        BACKUP,
        NOTIFY,
    ]


async def test_mark_unknown_job_paused(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    from borgitory.services.jobs.job_database_manager import JobDatabaseManager

    assert (
        await JobDatabaseManager(session_maker).mark_job_paused(uuid.uuid4(), None)
        is False
    )


async def test_paused_job_stays_paused_until_its_replacement_exists(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Mock
) -> None:
    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(
        session_maker,
        repository_id,
        JobStatusEnum.PAUSED,
        resume_tasks=[BACKUP],
        task_statuses=[TaskStatusEnum.RUNNING],
    )
    service = _service(session_maker, job_manager)
    status_while_resuming: List[str] = []
    new_job_id = uuid.uuid4()

    async def resume(**kwargs: object) -> uuid.UUID:
        status_while_resuming.append((await _job(session_maker, job_id)).status)
        return new_job_id

    job_manager.create_composite_job.side_effect = resume
    with patch.object(service, "_release_repository_lock", new_callable=AsyncMock):
        await service.recover_stale_jobs()

    # Had startup stopped before the new job was created, the next start would
    # still find the job paused, with its tasks to resume
    assert status_while_resuming == [JobStatusEnum.PAUSED]
    job = await _job(session_maker, job_id)
    assert job.status == JobStatusEnum.STOPPED
    assert job.error is not None and str(new_job_id) in job.error
    assert job.resume_tasks is None
    assert [t.status for t in await _tasks(session_maker, job_id)] == [
        TaskStatusEnum.STOPPED
    ]


async def test_job_that_cannot_be_resumed_has_its_tasks_failed(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Mock
) -> None:
    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(
        session_maker,
        repository_id,
        JobStatusEnum.PAUSED,
        resume_tasks=[BACKUP],
        task_statuses=[TaskStatusEnum.RUNNING, TaskStatusEnum.PENDING],
    )
    job_manager.create_composite_job.side_effect = RuntimeError("queue is closed")
    service = _service(session_maker, job_manager)

    with patch.object(service, "_release_repository_lock", new_callable=AsyncMock):
        await service.recover_stale_jobs()

    job = await _job(session_maker, job_id)
    assert job.resume_tasks is None
    assert job.finished_at is not None
    assert [t.status for t in await _tasks(session_maker, job_id)] == [
        TaskStatusEnum.FAILED,
        TaskStatusEnum.FAILED,
    ]


async def test_running_status_does_not_replace_a_pause(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    from borgitory.services.jobs.job_database_manager import JobDatabaseManager

    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(session_maker, repository_id, JobStatusEnum.PENDING)
    database_manager = JobDatabaseManager(session_maker)
    await database_manager.mark_job_paused(job_id, [BACKUP.to_dict()])

    updated = await database_manager.update_job_status(job_id, JobStatusEnum.RUNNING)

    assert updated is False
    job = await _job(session_maker, job_id)
    assert job.status == JobStatusEnum.PAUSED
    assert job.resume_tasks == [BACKUP.to_dict()]


async def test_finishing_status_replaces_a_pause(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    from borgitory.services.jobs.job_database_manager import JobDatabaseManager

    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(session_maker, repository_id, JobStatusEnum.PAUSED)
    database_manager = JobDatabaseManager(session_maker)

    assert await database_manager.update_job_status(
        job_id, JobStatusEnum.COMPLETED, now_utc()
    )
    assert (await _job(session_maker, job_id)).status == JobStatusEnum.COMPLETED


async def test_running_status_is_saved_for_a_job_that_is_not_paused(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    from borgitory.services.jobs.job_database_manager import JobDatabaseManager

    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(session_maker, repository_id, JobStatusEnum.PENDING)

    assert await JobDatabaseManager(session_maker).update_job_status(
        job_id, JobStatusEnum.RUNNING
    )
    assert (await _job(session_maker, job_id)).status == JobStatusEnum.RUNNING


async def test_job_whose_replacement_was_not_saved_stays_paused(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Mock
) -> None:
    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(
        session_maker, repository_id, JobStatusEnum.PAUSED, resume_tasks=[BACKUP]
    )
    job_manager.create_composite_job.side_effect = JobNotSavedError("disk I/O error")
    service = _service(session_maker, job_manager)

    with patch.object(service, "_release_repository_lock", new_callable=AsyncMock):
        await service.recover_stale_jobs()

    # Resumed on the next start instead
    job = await _job(session_maker, job_id)
    assert job.status == JobStatusEnum.PAUSED
    assert job.resume_tasks == [BACKUP.to_dict()]


async def test_failed_resume_fails_the_task_the_shutdown_stopped(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Mock
) -> None:
    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(
        session_maker, repository_id, JobStatusEnum.PAUSED, resume_tasks=[BACKUP]
    )
    async with session_maker() as db:
        for order, (status, error) in enumerate(
            [
                (TaskStatusEnum.COMPLETED, None),
                (TaskStatusEnum.STOPPED, "Stopped by user"),
                (TaskStatusEnum.STOPPED, PAUSED_TASK_MESSAGE),
                (TaskStatusEnum.PENDING, None),
            ]
        ):
            task = JobTask()
            task.job_id = StringUUID(job_id.hex)
            task.task_type = "backup"
            task.task_name = f"task {order}"
            task.status = status
            task.error = error
            task.task_order = order
            db.add(task)
        await db.commit()
    job_manager.create_composite_job.side_effect = RuntimeError("queue is closed")
    service = _service(session_maker, job_manager)

    with patch.object(service, "_release_repository_lock", new_callable=AsyncMock):
        await service.recover_stale_jobs()

    assert [t.status for t in await _tasks(session_maker, job_id)] == [
        TaskStatusEnum.COMPLETED,
        TaskStatusEnum.STOPPED,
        TaskStatusEnum.FAILED,
        TaskStatusEnum.FAILED,
    ]


async def test_paused_job_with_a_failed_task_is_not_resumed(
    session_maker: async_sessionmaker[AsyncSession], job_manager: Mock
) -> None:
    """Its plan can have been saved before the failure was recorded"""
    repository_id = await _add_repository(session_maker)
    job_id = await _add_job(
        session_maker,
        repository_id,
        JobStatusEnum.PAUSED,
        resume_tasks=[BACKUP, NOTIFY],
        task_statuses=[TaskStatusEnum.FAILED, TaskStatusEnum.PENDING],
    )
    service = _service(session_maker, job_manager)

    with patch.object(service, "_release_repository_lock", new_callable=AsyncMock):
        await service.recover_stale_jobs()

    job_manager.create_composite_job.assert_not_called()
    job = await _job(session_maker, job_id)
    assert job.status == JobStatusEnum.FAILED
    assert job.resume_tasks is None
