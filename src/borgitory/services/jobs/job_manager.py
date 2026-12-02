"""
Job Manager - Consolidated modular job management system

This file consolidates the job management functionality from multiple files into a single,
clean architecture following the same pattern as other services in the application.
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import (
    Dict,
    Optional,
    List,
    AsyncGenerator,
    Set,
    TYPE_CHECKING,
)

from borgitory.models.job_results import JobStatusEnum, JobStatus, JobTypeEnum
from borgitory.utils.background_tasks import BackgroundTaskSet, SHUTDOWN_CANCEL_TIMEOUT
from borgitory.utils.datetime_utils import now_utc
from borgitory.protocols.job_protocols import TaskDefinition
from borgitory.services.jobs.job_models import (
    JobManagerConfig,
    JobManagerDependencies,
    BorgJob,
    BorgJobTask,
    JobNotSavedError,
    PAUSED_TASK_MESSAGE,
    TaskTypeEnum,
    TaskStatusEnum,
)
from borgitory.services.jobs.job_output_manager import JobOutputStreamResponse
from borgitory.services.jobs.job_manager_factory import JobManagerFactory
from borgitory.services.jobs.job_queue_manager import QueuedJob, JobPriority
from borgitory.services.jobs.broadcaster.event_type import EventType
from borgitory.services.jobs.broadcaster.job_event import JobEvent
from borgitory.services.jobs.task_executors import (
    BackupTaskExecutor,
    PruneTaskExecutor,
    CompactTaskExecutor,
    CheckTaskExecutor,
    CloudSyncTaskExecutor,
    NotificationTaskExecutor,
    HookTaskExecutor,
)

if TYPE_CHECKING:
    from borgitory.models.database import Repository, Schedule
logger = logging.getLogger(__name__)

# Finished jobs stay in memory this long (for live views), then are evicted.
FINISHED_JOB_RETENTION = timedelta(hours=1)
TERMINAL_JOB_STATUSES = frozenset(
    {
        JobStatusEnum.COMPLETED,
        JobStatusEnum.FAILED,
        JobStatusEnum.CANCELLED,
        JobStatusEnum.STOPPED,
        JobStatusEnum.PAUSED,
    }
)
ACTIVE_JOB_STATUSES = frozenset(
    {JobStatusEnum.PENDING, JobStatusEnum.QUEUED, JobStatusEnum.RUNNING}
)
# Tasks a paused job runs again on resume: those not started or not finished,
# including the one a shutdown interrupted (STOPPED once the job records it)
RESUMABLE_TASK_STATUSES = frozenset(
    {
        TaskStatusEnum.PENDING,
        TaskStatusEnum.QUEUED,
        TaskStatusEnum.RUNNING,
        TaskStatusEnum.STOPPED,
    }
)
# Tasks that do the job's actual work; pre-job hooks run again before these on resume
WORK_TASK_TYPES = frozenset(
    {
        TaskTypeEnum.BACKUP,
        TaskTypeEnum.PRUNE,
        TaskTypeEnum.COMPACT,
        TaskTypeEnum.CHECK,
        TaskTypeEnum.CLOUD_SYNC,
    }
)
# Shutdown timings. With the executor's process timeouts and uvicorn's graceful
# shutdown they must fit in the documented one-minute stop grace period
# (test_shutdown_fits_in_stop_grace_period).
# Time allowed for saving paused jobs, in all, before borg is interrupted
PAUSE_SAVE_TIMEOUT = 5.0
# How long paused jobs get to record how their interrupted task ended
PAUSED_JOB_SETTLE_TIMEOUT = 3.0
# Time allowed for updating the saved pauses once the jobs have stopped
PAUSE_UPDATE_TIMEOUT = 3.0


@dataclass
class _Pause:
    """A job a shutdown paused, and whether that has been saved"""

    resume_tasks: Optional[List[Dict[str, object]]]
    # None while the first save is under way
    saved: Optional[bool] = None


def _remaining_task_definitions(job: BorgJob) -> Optional[List[Dict[str, object]]]:
    """Definitions of the tasks a job paused by a shutdown still has to run.

    That is every task that has not finished (or was interrupted), preceded by the job's pre-job hooks
    when real work remains, so whatever they prepare (a database dump, a stopped
    service) is prepared again. None when the job cannot be resumed: it was not
    built from task definitions, a task already failed (resuming would hide the
    failure), or nothing is left to run.
    """
    if not job.task_definitions or len(job.task_definitions) != len(job.tasks):
        return None
    if any(task.status == TaskStatusEnum.FAILED for task in job.tasks):
        return None

    remaining = [
        index
        for index, task in enumerate(job.tasks)
        if task.status in RESUMABLE_TASK_STATUSES
    ]
    if not remaining:
        return None

    work_remains = any(job.tasks[i].task_type in WORK_TASK_TYPES for i in remaining)
    selected = [
        index
        for index, task in enumerate(job.tasks)
        if index in remaining
        or (
            work_remains
            and task.task_type == TaskTypeEnum.HOOK
            and task.parameters.get("hook_type") == "pre"
        )
    ]
    return [job.task_definitions[index] for index in selected]


def _check_config_id_of(task_definitions: List[TaskDefinition]) -> Optional[int]:
    """The check policy used by the job's check task, if it was built from one"""
    for task_def in task_definitions:
        if task_def.type == TaskTypeEnum.CHECK:
            config_id = task_def.parameters.get("check_config_id")
            if isinstance(config_id, int) and not isinstance(config_id, bool):
                return config_id
    return None


class JobManager:
    """
    Main Job Manager using dependency injection and modular architecture
    """

    def __init__(
        self,
        config: Optional[JobManagerConfig] = None,
        dependencies: Optional[JobManagerDependencies] = None,
    ) -> None:
        self.config = config or JobManagerConfig()

        if dependencies is None:
            dependencies = JobManagerFactory.create_complete_dependencies()

        self.dependencies = dependencies

        self.executor = dependencies.job_executor
        self.output_manager = dependencies.output_manager
        self.queue_manager = dependencies.queue_manager
        self.event_broadcaster = dependencies.event_broadcaster
        self.database_manager = dependencies.database_manager
        self.notification_service = dependencies.notification_service

        self.jobs: Dict[uuid.UUID, BorgJob] = {}
        self._processes: Dict[uuid.UUID, asyncio.subprocess.Process] = {}
        self._job_tasks = BackgroundTaskSet("JobManager")
        # Set once shutdown starts signalling processes: a task failing after that
        # may have been stopped by the shutdown
        self._processes_interrupted = False
        # Paused jobs whose coroutine has recorded how its tasks ended
        self._settled_paused_jobs: Set[uuid.UUID] = set()
        # Pause writes still running when shutdown stopped waiting for them
        self._pending_pause_writes: Set["asyncio.Future[None]"] = set()

        self._initialized = False
        self._shutdown_requested = False

        # Initialize task executors
        self._init_task_executors()

        self._setup_callbacks()

    def _init_task_executors(self) -> None:
        """Initialize task executors with dependencies"""
        self.backup_executor = BackupTaskExecutor(
            self.executor,
            self.output_manager,
            self.event_broadcaster,
            self.database_manager,
        )
        self.prune_executor = PruneTaskExecutor(
            self.executor,
            self.output_manager,
            self.event_broadcaster,
            self.database_manager,
        )
        self.compact_executor = CompactTaskExecutor(
            self.executor,
            self.output_manager,
            self.event_broadcaster,
            self.database_manager,
        )
        self.check_executor = CheckTaskExecutor(
            self.executor,
            self.output_manager,
            self.event_broadcaster,
            self.database_manager,
        )
        self.cloud_sync_executor = CloudSyncTaskExecutor(
            self.executor,
            self.output_manager,
            self.event_broadcaster,
            self.dependencies.async_session_maker,
            self.dependencies.cloud_sync_service,
            self.database_manager,
        )
        self.notification_executor = NotificationTaskExecutor(
            self.executor,
            self.output_manager,
            self.event_broadcaster,
            self.dependencies.async_session_maker,
            self.dependencies.notification_service,
        )
        self.hook_executor = HookTaskExecutor(
            self.executor,
            self.output_manager,
            self.event_broadcaster,
            self.dependencies.hook_execution_service,
        )

    def _setup_callbacks(self) -> None:
        """Set up callbacks between modules"""
        if self.queue_manager:
            self.queue_manager.set_callbacks(
                job_start_callback=self._on_job_start,
                job_complete_callback=self._on_job_complete,
            )

    async def initialize(self) -> None:
        """Initialize all modules"""
        if self._initialized:
            return

        if self.queue_manager:
            await self.queue_manager.initialize()

        if self.event_broadcaster:
            await self.event_broadcaster.initialize()

        self._initialized = True
        logger.info("Job manager initialized successfully")

    async def start_borg_command(
        self,
        command: List[str],
        env: Optional[Dict[str, str]] = None,
        is_backup: bool = False,
    ) -> uuid.UUID:
        """Start a Borg command (now always creates composite job with one task)"""
        await self.initialize()

        job_id = uuid.uuid4()

        # Create the main task for this command
        command_str = " ".join(command[:3]) + ("..." if len(command) > 3 else "")
        main_task = BorgJobTask(
            task_type=TaskTypeEnum.COMMAND,
            task_name=f"Execute: {command_str}",
            status=TaskStatusEnum.QUEUED if is_backup else TaskStatusEnum.RUNNING,
            started_at=now_utc(),
        )

        # Create composite job (all jobs are now composite)
        job = BorgJob(
            id=job_id,
            command=command,
            job_type="composite",  # All jobs are now composite
            status=JobStatusEnum.QUEUED if is_backup else JobStatusEnum.RUNNING,
            started_at=now_utc(),
            tasks=[main_task],  # Always has at least one task
        )
        self._evict_finished_jobs()
        self.jobs[job_id] = job

        self.output_manager.create_job_output(job_id)

        if is_backup:
            await self.queue_manager.enqueue_job(
                job_id=job_id, job_type="backup", priority=JobPriority.NORMAL
            )
        else:
            await self._execute_composite_task(job, main_task, command, env)

        self.event_broadcaster.broadcast_event(
            EventType.JOB_STARTED,
            job_id=job_id,
            data={"command": command_str, "is_backup": is_backup},
        )

        return job_id

    async def _execute_composite_task(
        self,
        job: BorgJob,
        task: BorgJobTask,
        command: List[str],
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        """Execute a single task within a composite job"""
        job.status = JobStatusEnum.RUNNING
        task.status = TaskStatusEnum.RUNNING

        try:
            process = await self.executor.start_process(command, env)
            self._processes[job.id] = process

            def output_callback(line: str) -> None:
                # Provide default progress since callback now only receives line
                progress: Dict[str, object] = {}
                # Add output to both the task and the output manager
                task.output_lines.append(line)
                self.output_manager.append_output_line(job.id, line, "stdout", progress)

                self.event_broadcaster.broadcast_event(
                    EventType.JOB_OUTPUT,
                    job_id=job.id,
                    data={"line": line, "progress": None},  # No progress data
                )

            result = await self.executor.monitor_process_output(
                process, output_callback=output_callback
            )

            # Update task and job based on process result
            task.completed_at = now_utc()
            task.return_code = result.return_code

            if result.return_code == 0:
                task.status = TaskStatusEnum.COMPLETED
                job.status = JobStatusEnum.COMPLETED
            else:
                task.status = TaskStatusEnum.FAILED
                task.error = (
                    result.error
                    or f"Process failed with return code {result.return_code}"
                )
                job.status = JobStatusEnum.FAILED
                job.error = task.error

                logger.error(
                    f"Composite job task {job.id} execution failed: {result.stdout.decode('utf-8')}"
                )

            job.return_code = result.return_code
            job.completed_at = now_utc()

            if result.error:
                task.error = result.error
                job.error = result.error

            self.event_broadcaster.broadcast_event(
                EventType.JOB_COMPLETED
                if job.status == JobStatusEnum.COMPLETED
                else EventType.JOB_FAILED,
                job_id=job.id,
                data={"return_code": result.return_code, "status": job.status},
            )

        except Exception as e:
            task.status = TaskStatusEnum.FAILED
            task.error = str(e)
            task.completed_at = now_utc()
            job.status = JobStatusEnum.FAILED
            job.error = str(e)
            job.completed_at = now_utc()
            logger.error(f"Composite job task {job.id} execution failed: {e}")

            self.event_broadcaster.broadcast_event(
                EventType.JOB_FAILED, job_id=job.id, data={"error": str(e)}
            )

        finally:
            if job.id in self._processes:
                del self._processes[job.id]

    def _on_job_start(self, job_id: uuid.UUID, queued_job: QueuedJob) -> None:
        """Callback when queue manager starts a job"""
        job = self.jobs.get(job_id)
        if job and job.command:
            self._job_tasks.spawn(
                self._execute_simple_job(job, job.command), name=f"job-{job.id}"
            )

    def _on_job_complete(self, job_id: uuid.UUID, success: bool) -> None:
        """Callback when queue manager completes a job"""
        job = self.jobs.get(job_id)
        if job:
            logger.info(f"Job {job_id} completed with success={success}")

    async def create_composite_job(
        self,
        job_type: str,
        task_definitions: List["TaskDefinition"],
        repository: "Repository",
        schedule: Optional["Schedule"] = None,
        cloud_sync_config_id: Optional[int] = None,
    ) -> uuid.UUID:
        """Create a composite job with multiple tasks"""
        await self.initialize()

        job_id = uuid.uuid4()

        tasks = []
        for task_def in task_definitions:
            # Create parameters dict from the TaskDefinition
            parameters: Dict[str, object] = {
                "type": task_def.type,
                "name": task_def.name,
                **task_def.parameters,
            }
            if task_def.priority is not None:
                parameters["priority"] = task_def.priority
            if task_def.timeout is not None:
                parameters["timeout"] = task_def.timeout
            if task_def.retry_count is not None:
                parameters["retry_count"] = task_def.retry_count

            task = BorgJobTask(
                task_type=TaskTypeEnum(task_def.type),
                task_name=task_def.name,
                parameters=parameters,
            )
            tasks.append(task)

        job = BorgJob(
            id=job_id,
            job_type="composite",
            status=JobStatusEnum.PENDING,
            started_at=now_utc(),
            tasks=tasks,
            repository_id=repository.id,
            schedule=schedule,
            cloud_sync_config_id=cloud_sync_config_id,
            task_definitions=[task_def.to_dict() for task_def in task_definitions],
        )
        self._evict_finished_jobs()
        self.jobs[job_id] = job

        if self.database_manager:
            from borgitory.services.jobs.job_database_manager import DatabaseJobData

            db_job_data = DatabaseJobData(
                id=job_id,
                repository_id=repository.id,
                job_type=job_type,
                status=JobStatusEnum.PENDING,
                started_at=job.started_at,
                cloud_sync_config_id=cloud_sync_config_id,
                check_config_id=_check_config_id_of(task_definitions),
            )

            if await self.database_manager.create_database_job(db_job_data) is None:
                # Not run without a record: nothing would show it ran, and a job
                # resumed after a shutdown would lose its tasks if this one fails
                del self.jobs[job_id]
                raise JobNotSavedError(
                    f"Job {job_id} could not be saved to the database"
                )

            try:
                await self.database_manager.save_job_tasks(job_id, job.tasks)
                logger.info(f"Pre-saved {len(job.tasks)} tasks for job {job_id}")
            except Exception as e:
                logger.error(f"Failed to pre-save tasks for job {job_id}: {e}")

        self.output_manager.create_job_output(job_id)

        if self._shutdown_requested or self._is_paused(job):
            # Shutdown began while the job was being saved; its pause may have
            # been saved before the job's record existed, so save it here
            job.status = JobStatusEnum.PAUSED
            self._settled_paused_jobs.add(job.id)
            if not await self._save_pause(job.id, _remaining_task_definitions(job)):
                # Neither shutdown nor this could save it: it would not resume
                self.jobs.pop(job_id, None)
                raise JobNotSavedError(
                    f"Job {job_id} was created during shutdown and its pause could not be saved"
                )
            return job_id

        self._job_tasks.spawn(self._execute_composite_job(job), name=f"job-{job.id}")

        self.event_broadcaster.broadcast_event(
            EventType.JOB_STARTED,
            job_id=job_id,
            data={"job_type": job_type, "task_count": len(tasks)},
        )

        return job_id

    async def _execute_composite_job(self, job: BorgJob) -> None:
        """Execute a composite job with multiple sequential tasks"""
        if self._is_paused(job):
            return
        job.status = JobStatusEnum.RUNNING

        # Update job status in database
        if self.database_manager:
            await self.database_manager.update_job_status(job.id, JobStatusEnum.RUNNING)
        if self._is_paused(job):
            # A shutdown paused it while its status was being saved
            return

        self.event_broadcaster.broadcast_event(
            EventType.JOB_STATUS_CHANGED,
            job_id=job.id,
            data={
                "status": JobStatusEnum.RUNNING,
                "started_at": job.started_at.isoformat(),
            },
        )

        try:
            for task_index, task in enumerate(job.tasks):
                if self._is_paused(job):
                    await self._save_paused_job_tasks(job)
                    return

                job.current_task_index = task_index

                # Skip tasks that were already marked as skipped due to earlier failures
                if task.status == TaskStatusEnum.SKIPPED:
                    logger.info(
                        f"Skipping task {task.task_type} at index {task_index} - already marked as skipped"
                    )
                    continue

                task.status = TaskStatusEnum.RUNNING
                task.started_at = now_utc()

                self.event_broadcaster.broadcast_event(
                    EventType.TASK_STARTED,
                    job_id=job.id,
                    data={
                        "task_index": task_index,
                        "task_type": task.task_type,
                        "task_name": task.task_name,
                    },
                )

                # Execute the task based on its type using the appropriate executor
                try:
                    await self._execute_task_with_executor(job, task, task_index)

                    if self._is_paused(job):
                        await self._save_paused_job_tasks(job, task)
                        return

                    # Task status, return_code, and completed_at are already set by the individual task methods
                    # Just ensure completed_at is set if not already
                    if not task.completed_at:
                        task.completed_at = now_utc()

                    self.event_broadcaster.broadcast_event(
                        EventType.TASK_FAILED
                        if task.status == TaskStatusEnum.FAILED
                        else EventType.TASK_COMPLETED,
                        job_id=job.id,
                        data={
                            "task_index": task_index,
                            "status": task.status,
                            "return_code": task.return_code,
                        },
                    )

                    # Update task in database BEFORE checking if we should break
                    if self.database_manager:
                        try:
                            logger.info(
                                f"Saving task {task.task_type} to database - Status: {task.status}, Return Code: {task.return_code}, Output Lines: {len(task.output_lines)}"
                            )
                            await self.database_manager.save_job_tasks(
                                job.id, job.tasks
                            )
                            logger.info(
                                f"Successfully saved task {task.task_type} to database"
                            )
                        except Exception as e:
                            logger.error(f"Failed to update tasks in database: {e}")

                    if task.status == TaskStatusEnum.FAILED:
                        is_critical_hook_failure = (
                            task.task_type == TaskTypeEnum.HOOK
                            and task.parameters.get("critical_failure", False)
                        )
                        is_critical_task = task.task_type == TaskTypeEnum.BACKUP

                        if is_critical_hook_failure or is_critical_task:
                            failed_hook_name = task.parameters.get(
                                "failed_critical_hook_name", "unknown"
                            )
                            logger.error(
                                f"Critical {'hook' if is_critical_hook_failure else 'task'} "
                                f"{'(' + str(failed_hook_name) + ') ' if is_critical_hook_failure else ''}"
                                f"{task.task_type} failed, stopping job"
                            )

                            remaining_tasks = job.tasks[task_index + 1 :]
                            for remaining_task in remaining_tasks:
                                # Allow notification tasks to run even after critical failure
                                if (
                                    remaining_task.task_type
                                    == TaskTypeEnum.NOTIFICATION
                                ):
                                    logger.info(
                                        f"Keeping notification task {remaining_task.task_name} to report failure"
                                    )
                                    continue

                                if remaining_task.status == TaskStatusEnum.PENDING:
                                    remaining_task.status = TaskStatusEnum.SKIPPED
                                    remaining_task.completed_at = now_utc()
                                    remaining_task.output_lines.append(
                                        f"Task skipped due to critical {'hook' if is_critical_hook_failure else 'task'} failure"
                                    )
                                    logger.info(
                                        f"Marked task {remaining_task.task_type} as skipped due to critical failure"
                                    )

                            # Save all tasks to database after marking remaining as skipped
                            if self.database_manager:
                                try:
                                    logger.info(
                                        f"Saving all tasks to database after critical failure - Job: {job.id}"
                                    )
                                    await self.database_manager.save_job_tasks(
                                        job.id, job.tasks
                                    )
                                    logger.info(
                                        "Successfully saved all tasks to database after critical failure"
                                    )
                                except Exception as e:
                                    logger.error(
                                        f"Failed to update tasks in database after critical failure: {e}"
                                    )

                except Exception as e:
                    if self._is_paused(job):
                        await self._save_paused_job_tasks(job, task)
                        return

                    task.status = TaskStatusEnum.FAILED
                    task.error = str(e)
                    task.completed_at = now_utc()
                    logger.error(f"Task {task.task_type} in job {job.id} failed: {e}")

                    self.event_broadcaster.broadcast_event(
                        EventType.TASK_FAILED,
                        job_id=job.id,
                        data={"task_index": task_index, "error": str(e)},
                    )

                    if self.database_manager:
                        try:
                            logger.info(
                                f"Saving exception task {task.task_type} to database - Status: {task.status}, Return Code: {task.return_code}, Output Lines: {len(task.output_lines)}"
                            )
                            await self.database_manager.save_job_tasks(
                                job.id, job.tasks
                            )
                            logger.info(
                                f"Successfully saved exception task {task.task_type} to database"
                            )
                        except Exception as db_e:
                            logger.error(f"Failed to update tasks in database: {db_e}")

                    if task.task_type == TaskTypeEnum.BACKUP:
                        remaining_tasks = job.tasks[task_index + 1 :]
                        for remaining_task in remaining_tasks:
                            # Allow notification tasks to run even after critical exception
                            if remaining_task.task_type == TaskTypeEnum.NOTIFICATION:
                                logger.info(
                                    f"Keeping notification task {remaining_task.task_name} to report failure"
                                )
                                continue

                            if remaining_task.status == TaskStatusEnum.PENDING:
                                remaining_task.status = TaskStatusEnum.SKIPPED
                            remaining_task.completed_at = now_utc()
                            remaining_task.output_lines.append(
                                "Task skipped due to critical task exception"
                            )
                            logger.info(
                                f"Marked task {remaining_task.task_type} as skipped due to critical task exception"
                            )

                        # Save all tasks to database after marking remaining as skipped
                        if self.database_manager:
                            try:
                                logger.info(
                                    f"Saving all tasks to database after critical exception - Job: {job.id}"
                                )
                                await self.database_manager.save_job_tasks(
                                    job.id, job.tasks
                                )
                                logger.info(
                                    "Successfully saved all tasks to database after critical exception"
                                )
                            except Exception as db_e:
                                logger.error(
                                    f"Failed to update tasks in database after critical exception: {db_e}"
                                )

            if self._is_paused(job):
                await self._save_paused_job_tasks(job)
                return

            failed_tasks = [t for t in job.tasks if t.status == TaskStatusEnum.FAILED]
            completed_tasks = [
                t for t in job.tasks if t.status == TaskStatusEnum.COMPLETED
            ]
            skipped_tasks = [t for t in job.tasks if t.status == TaskStatusEnum.SKIPPED]
            finished_tasks = completed_tasks + skipped_tasks

            if len(finished_tasks) + len(failed_tasks) == len(job.tasks):
                if failed_tasks:
                    critical_task_failed = any(
                        t.task_type == TaskTypeEnum.BACKUP for t in failed_tasks
                    )
                    critical_hook_failed = any(
                        t.task_type == TaskTypeEnum.HOOK
                        and t.parameters.get("critical_failure", False)
                        for t in failed_tasks
                    )
                    job.status = (
                        JobStatusEnum.FAILED
                        if (critical_task_failed or critical_hook_failed)
                        else JobStatusEnum.COMPLETED
                    )
                else:
                    job.status = JobStatusEnum.COMPLETED
            else:
                job.status = JobStatusEnum.FAILED

            job.completed_at = now_utc()

            # Update final job status
            if self.database_manager:
                await self.database_manager.update_job_status(
                    job.id, job.status, job.completed_at
                )

            self.event_broadcaster.broadcast_event(
                EventType.JOB_COMPLETED
                if job.status == JobStatusEnum.COMPLETED
                else EventType.JOB_FAILED,
                job_id=job.id,
                data={
                    "status": job.status,
                    "completed_at": job.completed_at.isoformat(),
                },
            )

        except Exception as e:
            job.status = JobStatusEnum.FAILED
            job.error = str(e)
            job.completed_at = now_utc()
            logger.error(f"Composite job {job.id} execution failed: {e}")

            if self.database_manager:
                await self.database_manager.update_job_status(
                    job.id, JobStatusEnum.FAILED, job.completed_at, None, str(e)
                )

            self.event_broadcaster.broadcast_event(
                EventType.JOB_FAILED, job_id=job.id, data={"error": str(e)}
            )

    @staticmethod
    def _is_paused(job: BorgJob) -> bool:
        """Whether a shutdown paused the job. A function, not an inline check, since
        the status changes from outside while the job's coroutine is suspended."""
        return job.status == JobStatusEnum.PAUSED

    async def _save_paused_job_tasks(
        self, job: BorgJob, interrupted_task: Optional[BorgJobTask] = None
    ) -> None:
        """Record the tasks of a job a shutdown paused; the job's own status is
        already saved as paused.

        The task the shutdown interrupted is recorded as stopped, to run again on
        resume. A task that finished, was skipped, or failed before the shutdown
        signalled any process keeps its outcome.
        """
        self._settled_paused_jobs.add(job.id)
        if interrupted_task is not None and interrupted_task.status not in (
            TaskStatusEnum.COMPLETED,
            TaskStatusEnum.SKIPPED,
        ):
            # One that failed before any process was signalled failed on its own;
            # resuming it would hide the failure
            failed_on_its_own = (
                interrupted_task.status == TaskStatusEnum.FAILED
                and not self._processes_interrupted
            )
            if not failed_on_its_own:
                self._mark_interrupted(interrupted_task)

        if self.database_manager:
            try:
                await self.database_manager.save_job_tasks(job.id, job.tasks)
            except Exception as e:
                logger.error(f"Failed to save tasks of paused job {job.id}: {e}")

    @staticmethod
    def _mark_interrupted(interrupted_task: BorgJobTask) -> None:
        interrupted_task.status = TaskStatusEnum.STOPPED
        interrupted_task.error = PAUSED_TASK_MESSAGE
        interrupted_task.completed_at = now_utc()
        interrupted_task.output_lines.append(PAUSED_TASK_MESSAGE)

    async def _execute_task_with_executor(
        self, job: BorgJob, task: BorgJobTask, task_index: int
    ) -> bool:
        """Execute a task using the appropriate executor"""
        # For post-hooks, determine if job has failed so far
        job_has_failed = False
        if task.task_type == TaskTypeEnum.HOOK:
            hook_type = task.parameters.get("hook_type", "unknown")
            if hook_type == "post":
                # Check if any previous tasks have failed
                previous_tasks = job.tasks[:task_index]
                job_has_failed = any(
                    t.status == TaskStatusEnum.FAILED
                    and (
                        t.task_type == TaskTypeEnum.BACKUP  # Critical task types
                        or (
                            t.task_type == TaskTypeEnum.HOOK
                            and t.parameters.get("critical_failure", False)
                        )  # Critical hooks
                    )
                    for t in previous_tasks
                )

        # Route to appropriate executor
        if task.task_type == TaskTypeEnum.BACKUP:
            return await self.backup_executor.execute_backup_task(job, task)
        elif task.task_type == TaskTypeEnum.PRUNE:
            return await self.prune_executor.execute_prune_task(job, task, task_index)
        elif task.task_type == TaskTypeEnum.COMPACT:
            return await self.compact_executor.execute_compact_task(
                job, task, task_index
            )
        elif task.task_type == TaskTypeEnum.CHECK:
            return await self.check_executor.execute_check_task(job, task, task_index)
        elif task.task_type == TaskTypeEnum.CLOUD_SYNC:
            return await self.cloud_sync_executor.execute_cloud_sync_task(
                job, task, task_index
            )
        elif task.task_type == TaskTypeEnum.NOTIFICATION:
            return await self.notification_executor.execute_notification_task(
                job, task, task_index
            )
        elif task.task_type == TaskTypeEnum.HOOK:
            return await self.hook_executor.execute_hook_task(
                job, task, task_index, job_has_failed
            )
        else:
            logger.warning(f"Unknown task type: {task.task_type}")
            task.status = TaskStatusEnum.FAILED
            task.return_code = 1
            task.error = f"Unknown task type: {task.task_type}"
            return False

    async def _execute_simple_job(
        self, job: BorgJob, command: List[str], env: Optional[Dict[str, str]] = None
    ) -> None:
        """Execute a simple single-command job (for test compatibility)"""
        job.status = JobStatusEnum.RUNNING

        try:
            process = await self.executor.start_process(command, env)
            self._processes[job.id] = process

            def output_callback(line: str) -> None:
                # Provide default progress since callback now only receives line
                progress: Dict[str, object] = {}
                self.output_manager.append_output_line(job.id, line, "stdout", progress)

                self.event_broadcaster.broadcast_event(
                    EventType.JOB_OUTPUT,
                    job_id=job.id,
                    data={"line": line, "progress": None},  # No progress data
                )

            result = await self.executor.monitor_process_output(
                process, output_callback=output_callback
            )

            job.status = (
                JobStatusEnum.COMPLETED
                if result.return_code == 0
                else JobStatusEnum.FAILED
            )
            job.return_code = result.return_code
            job.completed_at = now_utc()

            if result.error:
                job.error = result.error

            self.event_broadcaster.broadcast_event(
                EventType.JOB_COMPLETED
                if job.status == JobStatusEnum.COMPLETED
                else EventType.JOB_FAILED,
                job_id=job.id,
                data={"return_code": result.return_code, "status": job.status},
            )

        except Exception as e:
            job.status = JobStatusEnum.FAILED
            job.error = str(e)
            job.completed_at = now_utc()
            logger.error(f"Job {job.id} execution failed: {e}")

            self.event_broadcaster.broadcast_event(
                EventType.JOB_FAILED, job_id=job.id, data={"error": str(e)}
            )

        finally:
            if job.id in self._processes:
                del self._processes[job.id]

    # Public API methods
    def subscribe_to_events(self) -> Optional[asyncio.Queue[JobEvent]]:
        """Subscribe to job events"""
        if self.dependencies.event_broadcaster:
            return self.dependencies.event_broadcaster.subscribe_client()
        return None

    def unsubscribe_from_events(self, client_queue: asyncio.Queue[JobEvent]) -> bool:
        """Unsubscribe from job events"""
        if self.dependencies.event_broadcaster:
            return self.dependencies.event_broadcaster.unsubscribe_client(client_queue)
        return False

    async def stream_job_output(
        self, job_id: uuid.UUID
    ) -> AsyncGenerator[Dict[str, object], None]:
        """Stream job output"""
        if self.output_manager:
            async for output in self.output_manager.stream_job_output(job_id):
                yield output
        else:
            return

    def get_job(self, job_id: uuid.UUID) -> Optional[BorgJob]:
        """Get job by ID"""
        return self.jobs.get(job_id)

    def list_jobs(self) -> Dict[uuid.UUID, BorgJob]:
        """List all jobs"""
        return self.jobs.copy()

    async def get_job_output(
        self, job_id: uuid.UUID
    ) -> AsyncGenerator[Dict[str, object], None]:
        """Get real-time job output"""
        if self.output_manager:
            async for output in self.output_manager.stream_job_output(job_id):
                yield output
        else:
            return

    async def cancel_job(self, job_id: uuid.UUID) -> bool:
        """Cancel a running job"""
        job = self.jobs.get(job_id)
        if not job:
            return False

        if job.status not in ["running", "queued"]:
            return False

        if job_id in self._processes:
            process = self._processes[job_id]
            success = await self.executor.terminate_process(process)
            if success:
                del self._processes[job_id]

        job.status = JobStatusEnum.CANCELLED
        job.completed_at = now_utc()

        if self.database_manager:
            await self.database_manager.update_job_status(
                job_id, JobStatusEnum.CANCELLED, job.completed_at
            )

        self.event_broadcaster.broadcast_event(
            EventType.JOB_CANCELLED,
            job_id=job_id,
            data={"cancelled_at": job.completed_at.isoformat()},
        )

        return True

    async def stop_job(self, job_id: uuid.UUID) -> Dict[str, object]:
        """Stop a running job, killing current task and skipping remaining tasks"""
        job = self.jobs.get(job_id)
        if not job:
            return {
                "success": False,
                "error": "Job not found",
                "error_code": "JOB_NOT_FOUND",
            }

        if job.status not in ["running", "queued"]:
            return {
                "success": False,
                "error": f"Cannot stop job in status: {job.status}",
                "error_code": "INVALID_STATUS",
            }

        current_task_killed = False
        tasks_skipped = 0

        # Kill current running process if exists
        if job_id in self._processes:
            process = self._processes[job_id]
            success = await self.executor.terminate_process(process)
            if success:
                del self._processes[job_id]
                current_task_killed = True

        # For composite jobs, mark remaining tasks as skipped
        if job.job_type == "composite" and job.tasks:
            current_index = job.current_task_index

            # Mark current task as stopped if it was running
            if current_index < len(job.tasks):
                current_task = job.tasks[current_index]
                if current_task.status == TaskStatusEnum.RUNNING:
                    current_task.status = TaskStatusEnum.STOPPED
                    current_task.completed_at = now_utc()
                    current_task.error = "Manually stopped by user"

            # Skip all remaining tasks (even critical/always_run ones since this is manual)
            for i in range(current_index + 1, len(job.tasks)):
                task = job.tasks[i]
                if task.status in [TaskStatusEnum.PENDING, TaskStatusEnum.QUEUED]:
                    task.status = TaskStatusEnum.SKIPPED
                    task.completed_at = now_utc()
                    task.error = "Skipped due to manual job stop"
                    tasks_skipped += 1

        # Mark job as stopped
        job.status = JobStatusEnum.STOPPED
        job.completed_at = now_utc()
        job.error = "Manually stopped by user"

        # Update database
        if self.database_manager:
            await self.database_manager.update_job_status(
                job_id, JobStatusEnum.STOPPED, job.completed_at
            )

        # Broadcast stop event
        self.event_broadcaster.broadcast_event(
            EventType.JOB_CANCELLED,  # Reuse existing event type
            job_id=job_id,
            data={
                "stopped_at": job.completed_at.isoformat(),
                "reason": "manual_stop",
                "tasks_skipped": tasks_skipped,
                "current_task_killed": current_task_killed,
            },
        )

        return {
            "success": True,
            "message": f"Job stopped successfully. {tasks_skipped} tasks skipped.",
            "tasks_skipped": tasks_skipped,
            "current_task_killed": current_task_killed,
        }

    def _evict_finished_jobs(self) -> int:
        """Drop finished jobs from memory once past the retention window.

        Finished jobs are persisted to the database, which is what history views
        read; keeping them in memory forever leaks their task output. Called on
        every new job, so memory stays bounded by job rate x retention.
        """
        cutoff = now_utc() - FINISHED_JOB_RETENTION
        expired = [
            job_id
            for job_id, job in self.jobs.items()
            if job.status in TERMINAL_JOB_STATUSES
            and job.completed_at is not None
            and job.completed_at < cutoff
        ]
        for job_id in expired:
            self.cleanup_job(job_id)
        if expired:
            logger.debug(f"Evicted {len(expired)} finished job(s) from memory")
        return len(expired)

    def cleanup_job(self, job_id: uuid.UUID) -> bool:
        """Clean up job resources"""
        if job_id in self.jobs:
            job = self.jobs[job_id]
            logger.debug(f"Cleaning up job {job_id} (status: {job.status})")

            del self.jobs[job_id]

            self.output_manager.clear_job_output(job_id)

            if job_id in self._processes:
                del self._processes[job_id]

            return True
        return False

    def get_queue_status(self) -> Dict[str, int]:
        """Get queue manager status"""
        if self.queue_manager:
            stats = self.queue_manager.get_queue_stats()
            if stats:
                # Convert dataclass to dict for backward compatibility
                return {
                    "max_concurrent_backups": self.queue_manager.max_concurrent_backups,
                    "running_backups": stats.running_jobs,
                    "queued_backups": stats.total_queued,
                    "available_slots": stats.available_slots,
                    "queue_size": stats.total_queued,
                }
            return {}
        return {}

    def get_active_jobs_count(self) -> int:
        """Get count of active (running/queued) jobs"""
        return len([j for j in self.jobs.values() if j.status in ["running", "queued"]])

    def get_job_status(self, job_id: uuid.UUID) -> Optional[JobStatus]:
        """Get job status information"""
        job = self.jobs.get(job_id)
        if not job:
            return None

        # Convert job_type string to JobTypeEnum
        try:
            job_type_enum = JobTypeEnum(job.job_type)
        except ValueError:
            # Default to COMPOSITE if job_type doesn't match enum values
            job_type_enum = JobTypeEnum.COMPOSITE

        # Convert status string to JobStatusEnum
        try:
            status_enum = JobStatusEnum(job.status)
        except ValueError:
            # Default to PENDING if status doesn't match enum values
            status_enum = JobStatusEnum.PENDING

        return JobStatus(
            id=job.id,
            status=status_enum,
            job_type=job_type_enum,
            started_at=job.started_at,
            completed_at=job.completed_at,
            return_code=job.return_code,
            error=job.error,
            current_task_index=job.current_task_index if job.tasks else None,
            total_tasks=len(job.tasks) if job.tasks else 0,
        )

    async def get_job_output_stream(
        self, job_id: uuid.UUID, last_n_lines: Optional[int] = None
    ) -> "JobOutputStreamResponse":
        """Get job output stream data"""
        # Get output from output manager (don't require job to exist, just output)
        job_output = self.output_manager.get_job_output(job_id)
        if job_output:
            # job_output.lines contains OutputLine objects
            lines = list(job_output.lines)
            if last_n_lines is not None and last_n_lines > 0:
                lines = lines[-last_n_lines:]
            return JobOutputStreamResponse(
                lines=lines,
                progress=job_output.current_progress.copy(),
                total_lines=job_output.total_lines,
            )

        return JobOutputStreamResponse(
            lines=[],
            progress={},
            total_lines=0,
        )

    def get_queue_stats(self) -> Dict[str, int]:
        """Get queue statistics (alias for get_queue_status)"""
        return self.get_queue_status()

    async def stream_all_job_updates(self) -> AsyncGenerator[JobEvent, None]:
        """Stream all job updates via event broadcaster"""
        async for event in self.event_broadcaster.stream_all_events():
            yield event

    async def _pause_active_jobs(self) -> None:
        """Pause every active job so it resumes on the next startup.

        The pause (and the tasks left to run) is saved first, so it survives
        even if the process is killed before its borg processes exit. Running
        processes are then interrupted: borg checkpoints and releases the
        repository lock, so the next start does not find the repository locked.
        Once the jobs have stopped, the saved pauses are brought up to date with
        any task that finished in the meantime, and pauses that could not be
        saved are saved again.

        Database writes are waited for with a time limit but not cancelled: a
        locked SQLite write can take seconds to cancel, which would delay
        interrupting borg.
        """
        # Select and pause in one pass, with no await in between, so a job cannot
        # finish after being selected and still be marked paused
        pauses: Dict[uuid.UUID, _Pause] = {}
        for job in self.jobs.values():
            if job.status in ACTIVE_JOB_STATUSES:
                pauses[job.id] = _Pause(_remaining_task_definitions(job))
                job.status = JobStatusEnum.PAUSED
        if not pauses:
            return

        logger.info(f"Pausing {len(pauses)} active job(s) for shutdown")
        saving = asyncio.ensure_future(self._save_pauses(pauses))
        await self._wait_for_pause_writes(saving, PAUSE_SAVE_TIMEOUT, "Saving")

        self._processes_interrupted = True
        await self.executor.interrupt_running_processes(
            timeout=self.config.shutdown_timeout
        )
        await self._job_tasks.wait_all(timeout=PAUSED_JOB_SETTLE_TIMEOUT)

        updating = asyncio.ensure_future(self._update_saved_pauses(pauses))
        await self._wait_for_pause_writes(updating, PAUSE_UPDATE_TIMEOUT, "Updating")

    async def _wait_for_pause_writes(
        self, writes: "asyncio.Future[None]", timeout: float, what: str
    ) -> None:
        done, _ = await asyncio.wait({writes}, timeout=timeout)
        if not done:
            # Kept referenced; it may still finish before the process exits
            self._pending_pause_writes.add(writes)
            logger.error(
                f"{what} paused jobs did not finish within {timeout:g}s; a job whose "
                "pause was not saved is marked failed on restart and its lock released"
            )

    async def _save_pauses(self, pauses: Dict[uuid.UUID, "_Pause"]) -> None:
        for job_id, pause in pauses.items():
            pause.saved = await self._save_pause(job_id, pause.resume_tasks)
            if not pause.saved:
                logger.error(f"Pause of job {job_id} was not saved; trying again later")
            elif pause.resume_tasks:
                logger.info(
                    f"Paused job {job_id}: {len(pause.resume_tasks)} task(s) will resume on restart"
                )
            else:
                logger.info(f"Paused job {job_id}: it cannot be resumed")

    async def _save_pause(
        self, job_id: uuid.UUID, resume_tasks: Optional[List[Dict[str, object]]]
    ) -> bool:
        if not self.database_manager:
            return False
        try:
            return await self.database_manager.mark_job_paused(job_id, resume_tasks)
        except Exception as e:
            logger.error(f"Failed to save pause of job {job_id}: {e}")
            return False

    async def _save_completed(self, job: BorgJob) -> bool:
        if not self.database_manager or job.completed_at is None:
            return False
        try:
            return await self.database_manager.update_job_status(
                job.id, JobStatusEnum.COMPLETED, job.completed_at
            )
        except Exception as e:
            logger.error(f"Failed to save completion of job {job.id}: {e}")
            return False

    async def _update_saved_pauses(self, pauses: Dict[uuid.UUID, "_Pause"]) -> None:
        """Once the paused jobs have stopped, bring their saved pauses up to date.

        Tasks that finished while the jobs were being paused are not run again on
        restart; a job whose last task finished is recorded as completed; and a
        pause that could not be saved (the job's record may not have been created
        yet) is saved again. A job whose first save is still under way is left to
        it, as two writes for one job could commit in either order.
        """
        for job_id, pause in pauses.items():
            job = self.jobs.get(job_id)
            if job is None or not self._is_paused(job) or pause.saved is None:
                continue

            if job.tasks and all(
                task.status in (TaskStatusEnum.COMPLETED, TaskStatusEnum.SKIPPED)
                for task in job.tasks
            ):
                # Its last task finished while it was being paused
                job.status = JobStatusEnum.COMPLETED
                job.completed_at = now_utc()
                if await self._save_completed(job) or await self._save_completed(job):
                    logger.info(f"Job {job.id} finished while being paused")
                else:
                    logger.error(
                        f"Job {job.id} finished while being paused, but that could not "
                        "be saved; its last tasks may run again on restart"
                    )
                continue

            resume_tasks = _remaining_task_definitions(job)
            if resume_tasks is None and job.id not in self._settled_paused_jobs:
                # A task failed and the job has not yet recorded whether the
                # shutdown caused it: keep the plan saved when it was paused
                resume_tasks = pause.resume_tasks
            if pause.saved and resume_tasks == pause.resume_tasks:
                continue
            if await self._save_pause(job.id, resume_tasks) or await self._save_pause(
                job.id, resume_tasks
            ):
                pause.saved = True
                pause.resume_tasks = resume_tasks
                logger.info(
                    f"Paused job {job.id}: now {len(resume_tasks or [])} task(s) to resume"
                )
            else:
                logger.error(
                    f"Pause of job {job.id} could not be saved; it is marked failed on "
                    "restart and its lock released"
                )

    async def shutdown(self) -> None:
        """Shutdown the job manager, pausing active jobs so they resume on restart"""
        self._shutdown_requested = True
        logger.info("Shutting down job manager...")

        try:
            await self._pause_active_jobs()
        except Exception as e:
            logger.error(f"Failed to pause active jobs: {e}")

        # Stop job coroutines that are still running (composite jobs, etc.)
        await self._job_tasks.cancel_all(timeout=SHUTDOWN_CANCEL_TIMEOUT)

        # Shutdown modules
        if self.queue_manager:
            await self.queue_manager.shutdown()

        if self.event_broadcaster:
            await self.event_broadcaster.shutdown()

        # Clear data
        self.jobs.clear()
        self._processes.clear()

        logger.info("Job manager shutdown complete")
