"""
Job Manager Models - Data structures and configuration for job management
"""

import asyncio
from collections import deque
from datetime import datetime
from enum import Enum
from typing import (
    Deque,
    Iterable,
    Union,
    Dict,
    Optional,
    List,
    Callable,
    Coroutine,
    TYPE_CHECKING,
)
from dataclasses import dataclass, field
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from borgitory.models.job_results import JobStatusEnum
from borgitory.protocols.job_event_broadcaster_protocol import (
    JobEventBroadcasterProtocol,
)
from borgitory.protocols.command_protocols import ProcessExecutorProtocol
from borgitory.protocols.job_output_manager_protocol import JobOutputManagerProtocol
from borgitory.protocols.job_queue_manager_protocol import JobQueueManagerProtocol
from borgitory.protocols.job_database_manager_protocol import JobDatabaseManagerProtocol


if TYPE_CHECKING:
    from asyncio.subprocess import Process
    from borgitory.models.database import Schedule
    from borgitory.services.rclone_service import RcloneService
    from borgitory.services.cloud_providers.cloud_sync_service import (
        StorageFactory,
        CloudSyncService,
    )
    from borgitory.services.encryption_service import EncryptionService
    from borgitory.services.cloud_providers.registry import ProviderRegistry
    from borgitory.services.notifications.service import (
        NotificationService as ApplicationScopedNotificationService,
    )
    from borgitory.services.hooks.hook_execution_service import HookExecutionService


class TaskTypeEnum(str, Enum):
    """Task type enumeration"""

    BACKUP = "backup"
    PRUNE = "prune"
    COMPACT = "compact"
    CHECK = "check"
    CLOUD_SYNC = "cloud_sync"
    NOTIFICATION = "notification"
    HOOK = "hook"
    COMMAND = "command"
    INFO = "info"


class TaskStatusEnum(str, Enum):
    """Task status enumeration"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    QUEUED = "queued"
    STOPPED = "stopped"


if TYPE_CHECKING:
    from borgitory.protocols.command_protocols import ProcessExecutorProtocol
    from borgitory.dependencies import ApplicationScopedNotificationService
    from borgitory.services.cloud_providers.cloud_sync_service import StorageFactory
    from borgitory.services.encryption_service import EncryptionService
    from borgitory.services.cloud_providers.registry import ProviderRegistry
    from borgitory.services.hooks.hook_execution_service import HookExecutionService
    from borgitory.services.rclone_service import RcloneService


# Error of the task a shutdown interrupted, in a job that is resumed on restart
PAUSED_TASK_MESSAGE = "Interrupted by application shutdown; the job resumes on restart"


class JobNotSavedError(RuntimeError):
    """A job could not be saved to the database, so it was not started"""


@dataclass
class JobManagerConfig:
    """Configuration for the job manager"""

    # Concurrency settings
    max_concurrent_backups: int = 5
    max_concurrent_operations: int = 10

    # Output and storage settings
    max_output_lines_per_job: int = 1000

    # Queue settings
    queue_poll_interval: float = 0.1

    # SSE settings
    sse_keepalive_timeout: float = 30.0
    sse_max_queue_size: int = 100

    # Cloud backup settings
    max_concurrent_cloud_uploads: int = 3

    # Shutdown: how long running borg processes get to checkpoint and release
    # their repository locks before they are killed
    shutdown_timeout: float = 30.0


@dataclass
class JobManagerDependencies:
    """Injectable dependencies for the job manager"""

    # Core services - all required
    event_broadcaster: JobEventBroadcasterProtocol
    job_executor: ProcessExecutorProtocol
    output_manager: JobOutputManagerProtocol
    queue_manager: JobQueueManagerProtocol
    database_manager: JobDatabaseManagerProtocol
    async_session_maker: async_sessionmaker[AsyncSession]
    rclone_service: "RcloneService"
    encryption_service: "EncryptionService"
    storage_factory: "StorageFactory"
    provider_registry: "ProviderRegistry"
    notification_service: "ApplicationScopedNotificationService"
    hook_execution_service: "HookExecutionService"
    cloud_sync_service: "CloudSyncService"

    # External dependencies (for testing/customization)
    subprocess_executor: Optional[Callable[..., Coroutine[None, None, "Process"]]] = (
        field(default_factory=lambda: asyncio.create_subprocess_exec)
    )


# Upper bound on output retained per task (in memory and persisted). The most
# recent lines are kept, since that is where errors and summaries appear.
MAX_TASK_OUTPUT_LINES = 10_000

TaskOutputLine = Union[str, Dict[str, str]]


def _new_output_buffer(
    lines: Iterable[TaskOutputLine] = (),
) -> Deque[TaskOutputLine]:
    return deque(lines, maxlen=MAX_TASK_OUTPUT_LINES)


@dataclass
class BorgJobTask:
    """Individual task within a job"""

    task_type: TaskTypeEnum
    task_name: str
    status: TaskStatusEnum = TaskStatusEnum.PENDING
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    return_code: Optional[int] = None
    error: Optional[str] = None
    parameters: Dict[str, object] = field(default_factory=dict)
    output_lines: Deque[TaskOutputLine] = field(default_factory=_new_output_buffer)

    def __post_init__(self) -> None:
        # Accept any iterable (e.g. a list) but always store a bounded buffer
        if not (
            isinstance(self.output_lines, deque)
            and self.output_lines.maxlen == MAX_TASK_OUTPUT_LINES
        ):
            self.output_lines = _new_output_buffer(self.output_lines)


@dataclass
class BorgJob:
    """Represents a job in the manager"""

    id: uuid.UUID
    status: JobStatusEnum
    started_at: datetime
    completed_at: Optional[datetime] = None
    return_code: Optional[int] = None
    error: Optional[str] = None

    command: Optional[List[str]] = None

    job_type: str = "simple"  # 'simple' or 'composite'
    tasks: List[BorgJobTask] = field(default_factory=list)
    current_task_index: int = 0

    repository_id: Optional[int] = None
    schedule: Optional["Schedule"] = None

    cloud_sync_config_id: Optional[int] = None

    # The definitions the tasks were built from (one per task, JSON-serializable),
    # kept unmodified so a job paused by a shutdown can be rebuilt on startup
    task_definitions: List[Dict[str, object]] = field(default_factory=list)

    def get_current_task(self) -> Optional[BorgJobTask]:
        """Get the currently executing task (for composite jobs)"""
        if self.job_type == "composite" and 0 <= self.current_task_index < len(
            self.tasks
        ):
            return self.tasks[self.current_task_index]
        return None
