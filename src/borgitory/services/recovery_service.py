"""
Recovery service for handling crashed or interrupted jobs.

This service handles cleanup when the application restarts after being
shut down or crashed while jobs were running: it releases the repository
locks those jobs may have left behind, and resumes the jobs that a graceful
shutdown paused.
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import List, Optional, TYPE_CHECKING

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession

from borgitory.models.database import Job, JobTask, Repository
from borgitory.models.job_results import JobStatusEnum
from borgitory.protocols.command_executor_protocol import CommandExecutorProtocol
from borgitory.protocols.job_protocols import TaskDefinition
from borgitory.services.jobs.job_models import (
    JobNotSavedError,
    PAUSED_TASK_MESSAGE,
    TaskStatusEnum,
)
from borgitory.services.repositories.repository_environment import (
    build_repository_env_overrides,
)
from borgitory.utils.datetime_utils import now_utc
from borgitory.utils.security import create_borg_command

if TYPE_CHECKING:
    from borgitory.protocols.job_protocols import JobManagerProtocol

logger = logging.getLogger(__name__)

INTERRUPTED_JOB_STATUSES = [
    JobStatusEnum.PENDING,
    JobStatusEnum.QUEUED,
    JobStatusEnum.RUNNING,
    JobStatusEnum.PAUSED,
]
UNFINISHED_TASK_STATUSES = [
    TaskStatusEnum.PENDING,
    TaskStatusEnum.QUEUED,
    TaskStatusEnum.RUNNING,
    "in_progress",
]


@dataclass
class ResumableJob:
    """A job paused by a shutdown, to be run again on startup"""

    paused_job_id: uuid.UUID
    repository_id: int
    job_type: str
    cloud_sync_config_id: Optional[int]
    task_definitions: List[TaskDefinition]


class RecoveryService:
    """Service to recover from application shutdowns and crashes during job execution"""

    def __init__(
        self,
        command_executor: CommandExecutorProtocol,
        session_maker: async_sessionmaker[AsyncSession],
        job_manager: Optional["JobManagerProtocol"] = None,
    ) -> None:
        """Initialize RecoveryService.

        Args:
            command_executor: Runs borg break-lock, cross-platform
            session_maker: Database session factory
            job_manager: Resumes paused jobs; without it paused jobs are failed instead
        """
        self.command_executor = command_executor
        self.session_maker = session_maker
        self.job_manager = job_manager

    async def recover_stale_jobs(self) -> None:
        """
        Clean up jobs that were running when the app stopped, and resume the
        ones a graceful shutdown paused. Called on application startup.
        """
        logger.info("Starting recovery: checking for interrupted jobs...")

        resumable_jobs = await self.recover_database_job_records()
        await self.resume_paused_jobs(resumable_jobs)

        logger.info("Recovery complete")

    async def recover_database_job_records(self) -> List[ResumableJob]:
        """
        Close out database Job records that were still active when the app stopped
        and release the locks of their repositories.

        Jobs paused by a graceful shutdown that recorded tasks to resume are returned,
        to be resumed, and stay paused until they are; all other interrupted jobs
        are marked as failed.
        """
        resumable_jobs: List[ResumableJob] = []
        try:
            logger.info("Checking database for interrupted job records...")

            async with self.session_maker() as db:
                result = await db.execute(
                    select(Job).where(Job.status.in_(INTERRUPTED_JOB_STATUSES))
                )
                interrupted_jobs = result.scalars().all()

                if not interrupted_jobs:
                    logger.info("No interrupted database job records found")
                    return []

                logger.info(
                    f"Found {len(interrupted_jobs)} interrupted database job records"
                )

                unlocked_repository_ids: set[int] = set()
                for job in interrupted_jobs:
                    resumable = self._resumable_job(job)
                    if resumable and await self._has_failed_task(db, job.id):
                        # Its saved plan may predate the failure being recorded;
                        # resuming would hide the failure
                        logger.info(f"Not resuming job {job.id}: a task failed")
                        resumable = None
                    if resumable:
                        # Closed out once its replacement job exists, so its
                        # remaining tasks are not lost if startup stops before that
                        logger.info(
                            f"Resuming job {job.id} ({job.type}), paused by shutdown"
                        )
                        resumable_jobs.append(resumable)
                    else:
                        logger.info(
                            f"Cancelling database job record {job.id} ({job.type}) - was running since {job.started_at}"
                        )
                        task_error = "Task cancelled on startup - job was interrupted by application shutdown"
                        self._close_job(
                            job,
                            JobStatusEnum.FAILED,
                            f"Error: Job cancelled on startup - was running when application shut down (started: {job.started_at})",
                        )
                        await self._close_tasks(
                            db,
                            job.id,
                            TaskStatusEnum.FAILED,
                            task_error,
                            TaskStatusEnum.FAILED,
                            task_error,
                        )

                    # The job may have left its repository locked: a borg process
                    # killed before it could exit cleanly does not release its lock
                    if (
                        job.repository_id
                        and job.repository_id not in unlocked_repository_ids
                    ):
                        unlocked_repository_ids.add(job.repository_id)
                        repo_result = await db.execute(
                            select(Repository).where(Repository.id == job.repository_id)
                        )
                        repository = repo_result.scalar_one_or_none()
                        if repository:
                            logger.info(
                                f"Releasing repository lock for: {repository.name}"
                            )
                            await self._release_repository_lock(repository)
                        else:
                            logger.warning(
                                f"Repository {job.repository_id} not found in database for job {job.id}"
                            )

                await db.commit()
                logger.info("All interrupted database job records closed out")

        except Exception as e:
            logger.error(f"Error recovering database job records: {e}")
            return []

        return resumable_jobs

    @staticmethod
    def _close_job(job: Job, status: str, error: str) -> None:
        job.status = status
        job.error = error
        job.finished_at = now_utc()
        job.resume_tasks = None

    @staticmethod
    async def _close_tasks(
        db: AsyncSession,
        job_id: uuid.UUID,
        running_status: str,
        running_error: str,
        pending_status: str,
        pending_error: str,
    ) -> None:
        """Close out the tasks of an interrupted job that had not finished.

        The running task, or the one a shutdown stopped, gets the running status;
        the tasks after it the pending status.
        """
        task_result = await db.execute(
            select(JobTask).where(
                JobTask.job_id == job_id,
                or_(
                    JobTask.status.in_(UNFINISHED_TASK_STATUSES),
                    and_(
                        JobTask.status == TaskStatusEnum.STOPPED,
                        JobTask.error == PAUSED_TASK_MESSAGE,
                    ),
                ),
            )
        )
        for task in task_result.scalars().all():
            if task.status in (TaskStatusEnum.RUNNING, TaskStatusEnum.STOPPED):
                task.status = running_status
                task.error = running_error
            else:
                task.status = pending_status
                task.error = pending_error
            task.completed_at = now_utc()
            logger.info(
                f"  Task '{task.task_name}' marked as {TaskStatusEnum(task.status).value}"
            )

    @staticmethod
    async def _has_failed_task(db: AsyncSession, job_id: uuid.UUID) -> bool:
        result = await db.execute(
            select(JobTask.id)
            .where(JobTask.job_id == job_id, JobTask.status == TaskStatusEnum.FAILED)
            .limit(1)
        )
        return result.first() is not None

    def _resumable_job(self, job: Job) -> Optional[ResumableJob]:
        """The job to resume for a paused job record, if it can be resumed"""
        if self.job_manager is None or job.status != JobStatusEnum.PAUSED:
            return None
        if not job.resume_tasks or not job.repository_id:
            return None
        try:
            task_definitions = [
                TaskDefinition.from_dict(definition) for definition in job.resume_tasks
            ]
        except Exception as e:
            logger.warning(f"Paused job {job.id} has unreadable tasks to resume: {e}")
            return None

        return ResumableJob(
            paused_job_id=job.id,
            repository_id=job.repository_id,
            job_type=job.type,
            cloud_sync_config_id=job.cloud_sync_config_id,
            task_definitions=task_definitions,
        )

    async def resume_paused_jobs(self, resumable_jobs: List[ResumableJob]) -> None:
        """Start a new job for each paused job, running the tasks it had left"""
        if not resumable_jobs or self.job_manager is None:
            return

        for resumable in resumable_jobs:
            try:
                async with self.session_maker() as db:
                    result = await db.execute(
                        select(Repository).where(
                            Repository.id == resumable.repository_id
                        )
                    )
                    repository = result.scalar_one_or_none()
                    if repository is None:
                        raise ValueError(
                            f"repository {resumable.repository_id} no longer exists"
                        )

                    new_job_id = await self.job_manager.create_composite_job(
                        job_type=resumable.job_type,
                        task_definitions=resumable.task_definitions,
                        repository=repository,
                        schedule=None,
                        cloud_sync_config_id=resumable.cloud_sync_config_id,
                    )
                logger.info(
                    f"Resumed paused job {resumable.paused_job_id} as job {new_job_id}"
                )
            except JobNotSavedError as e:
                # Left paused, with its tasks, to be resumed on the next start
                logger.error(
                    f"Failed to resume paused job {resumable.paused_job_id}, "
                    f"trying again on the next start: {e}"
                )
                continue
            except Exception as e:
                logger.error(
                    f"Failed to resume paused job {resumable.paused_job_id}: {e}"
                )
                await self._mark_resume_failed(resumable.paused_job_id, str(e))
                continue

            await self._close_resumed_job(resumable.paused_job_id, new_job_id)

    async def _close_resumed_job(
        self, job_id: uuid.UUID, new_job_id: uuid.UUID
    ) -> None:
        """Close out a paused job now that a new job runs its remaining tasks.

        If startup stops before this is saved, the job is still paused and is
        resumed again on the next start: its remaining tasks may then run twice,
        which a backup handles by deduplicating, rather than not at all.
        """
        try:
            async with self.session_maker() as db:
                result = await db.execute(select(Job).where(Job.id == job_id))
                job = result.scalar_one_or_none()
                if job is None:
                    return
                self._close_job(
                    job,
                    JobStatusEnum.STOPPED,
                    f"Paused when the application shut down; resumed on restart as job {new_job_id}",
                )
                await self._close_tasks(
                    db,
                    job.id,
                    TaskStatusEnum.STOPPED,
                    "Interrupted by application shutdown; resumed on restart",
                    TaskStatusEnum.SKIPPED,
                    f"Resumed on restart as job {new_job_id}",
                )
                await db.commit()
        except Exception as e:
            logger.error(f"Failed to close out resumed job {job_id}: {e}")

    async def _mark_resume_failed(self, job_id: uuid.UUID, error: str) -> None:
        try:
            async with self.session_maker() as db:
                result = await db.execute(select(Job).where(Job.id == job_id))
                job = result.scalar_one_or_none()
                if job is None:
                    return
                self._close_job(
                    job,
                    JobStatusEnum.FAILED,
                    f"Error: Job paused when the application shut down could not be resumed: {error}",
                )
                task_error = "Task not resumed: the job could not be resumed on restart"
                await self._close_tasks(
                    db,
                    job.id,
                    TaskStatusEnum.FAILED,
                    task_error,
                    TaskStatusEnum.FAILED,
                    task_error,
                )
                await db.commit()
        except Exception as e:
            logger.error(f"Failed to record resume failure of job {job_id}: {e}")

    async def _release_repository_lock(self, repository: Repository) -> None:
        """Use borg break-lock to release any stale locks on a repository"""
        try:
            logger.info(f"Attempting to release lock on repository: {repository.name}")

            borg_command = create_borg_command(
                repository_path=repository.path,
                passphrase=repository.get_passphrase(),
                base_command="borg break-lock",
                additional_args=[],
                environment_overrides=build_repository_env_overrides(repository),
            )
            # Execute the break-lock command with a timeout using command executor
            process = await self.command_executor.create_subprocess(
                command=borg_command.command,
                env=borg_command.environment,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=30
                )

                if process.returncode == 0:
                    logger.info(
                        f"Successfully released lock on repository: {repository.name}"
                    )
                else:
                    # Log the error but don't fail - lock might not exist
                    stderr_text = stderr.decode() if stderr else "No error details"
                    logger.warning(
                        f"Break-lock returned {process.returncode} for {repository.name}: {stderr_text}"
                    )

            except asyncio.TimeoutError:
                logger.warning(
                    f"Break-lock timed out for repository: {repository.name}"
                )
                process.kill()

        except Exception as e:
            logger.error(f"Error releasing lock for repository {repository.name}: {e}")
