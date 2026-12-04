import logging
import math
import os
import random
import signal
import sys
import threading
from argparse import ArgumentParser, ArgumentTypeError, BooleanOptionalAction
from pathlib import Path
from types import FrameType

from django.conf import settings
from django.core.exceptions import SuspiciousOperation
from django.core.files import locks
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.db.utils import OperationalError
from django.utils.autoreload import DJANGO_AUTORELOAD_ENV, run_with_reloader
from django.utils.crypto import get_random_string

from django_tasks_db.backend import DatabaseBackend
from django_tasks_db.compat import (
    DEFAULT_TASK_BACKEND_ALIAS,
    DEFAULT_TASK_QUEUE_NAME,
    TASKS_LOGGER,
    InvalidTaskBackend,
    TaskContext,
    task_backends,
    task_finished,
    task_started,
)
from django_tasks_db.models import DBTaskResult
from django_tasks_db.utils import (
    exclusive_transaction,
    is_locked_database_exception,
    retry,
)
from django_tasks_db.worker_status import WorkerStatus

logger = logging.getLogger("django_tasks_db")


class Worker:
    def __init__(
        self,
        *,
        queue_names: list[str],
        interval: float,
        batch: bool,
        backend_name: str,
        startup_delay: bool,
        max_tasks: int | None,
        worker_id: str,
        excluded_queue_names: list[str],
        lock_file: Path | None,
        s6_notify_fd: int | None,
    ):
        self.queue_names = queue_names
        self.process_all_queues = "*" in queue_names
        self.excluded_queue_names = excluded_queue_names
        self.interval = max(0.001, interval)
        self.batch = batch
        self.backend_name = backend_name
        self.startup_delay = startup_delay
        self.max_tasks = max_tasks

        self.running_task = False
        self._uninterruptible = threading.Lock()
        self._signal_received = threading.Event()
        self._run_tasks = 0

        self.worker_id = worker_id

        self.status = WorkerStatus(
            worker_id=self.worker_id,
            lock_file=lock_file,
            sd_socket_path=os.environ.get("NOTIFY_SOCKET"),
            s6_notify_fd=s6_notify_fd,
        )

    @property
    def running(self) -> bool:
        return not self._signal_received.is_set()

    def shutdown(self, signum: int, frame: FrameType | None) -> None:
        if self._signal_received.is_set():
            if not self._uninterruptible.acquire(blocking=False):
                return
            try:
                logger.warning(
                    "Received %s - terminating current task.", signal.strsignal(signum)
                )
                sys.exit(1)
            finally:
                self._uninterruptible.release()
        else:
            self._signal_received.set()

        logger.warning(
            "Received %s - shutting down gracefully... (press Ctrl+C again to force)",
            signal.strsignal(signum),
        )

    def reload(self, signum: int, frame: FrameType | None) -> None:
        if self._signal_received.is_set():
            logger.warning(
                "Received %s - forcing shutdown...", signal.strsignal(signum)
            )
            sys.exit(1)
        else:
            self._signal_received.set()

        logger.warning("Received %s - shutting down...", signal.strsignal(signum))
        for thread in threading.enumerate():
            if "django-main-thread" == thread.name:
                thread.join()
                break
        sys.exit(0)

    def configure_signals(self, reloader: bool = False) -> None:
        handler = self.reload if reloader else self.shutdown

        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGTERM, handler)
        if hasattr(signal, "SIGQUIT"):
            signal.signal(signal.SIGQUIT, handler)

    def run(self) -> None:
        if self.startup_delay and self.interval:
            # Add a random small delay before starting to avoid a thundering herd
            delay = random.uniform(0, min(5.0, self.interval))  # noqa: S311
            self._signal_received.wait(timeout=delay)
            if not self.running:
                return

        with self._uninterruptible:
            if not self.status.mark_started():
                raise CommandError(
                    "Failed to mark worker as started - is another worker already running?"
                )

        try:
            self._run()
        finally:
            with self._uninterruptible:
                if not self.status.mark_stopped():
                    raise CommandError("Failed to mark worker as stopped.")

    def _enter_critical_section(self) -> bool:
        return self._uninterruptible.acquire()

    def _exit_critical_section(self) -> None:
        try:
            self._uninterruptible.release()
        except RuntimeError:
            pass

    def _run(self) -> None:
        logger.info(
            "Starting worker worker_id=%s queues=%s",
            self.worker_id,
            ",".join(self.queue_names),
        )

        while self.running:
            # Check for dropped/expired connections right after waking up
            close_old_connections()

            self._enter_critical_section()

            try:
                tasks = DBTaskResult.objects.ready().filter(
                    backend_name=self.backend_name
                )
                if not self.process_all_queues:
                    tasks = tasks.filter(queue_name__in=self.queue_names)
                if self.excluded_queue_names:
                    tasks = tasks.exclude(queue_name__in=self.excluded_queue_names)

                with exclusive_transaction(tasks.db):
                    try:
                        task_result = tasks.get_locked()
                        retrieved_task_result = True

                        if task_result is not None:
                            # "claim" the task, so it isn't run by another worker process
                            task_result.claim(self.worker_id)
                    except OperationalError as e:
                        retrieved_task_result = False

                        # Ignore locked databases and keep trying.
                        # It should unlock eventually.
                        if is_locked_database_exception(e):
                            task_result = None
                        else:
                            raise

                self.status.ping()

                if self.running and task_result is not None:
                    self._exit_critical_section()
                    self.run_task(task_result)
                elif task_result is not None and retrieved_task_result:
                    try:
                        self._relinquish_task(task_result)
                    finally:
                        retrieved_task_result = False
                        task_result = None
            finally:
                # Emulate Django's request behaviour and check for expired
                # database connections periodically.
                close_old_connections()

                self._exit_critical_section()

            if self.batch and retrieved_task_result and task_result is None:
                # If we're running in "batch" mode, terminate the loop (and thus the worker)
                logger.info(
                    "No more tasks to run for worker_id=%s - exiting gracefully.",
                    self.worker_id,
                )
                return

            if self.max_tasks is not None and self._run_tasks >= self.max_tasks:
                logger.info(
                    "Run maximum tasks (%d) on worker=%s - exiting gracefully.",
                    self._run_tasks,
                    self.worker_id,
                )
                return

            # If ctrl-c has just interrupted a task, self.running was cleared,
            # and we should not sleep, but rather exit immediately.
            if self.running and not task_result:
                # Wait before checking for another task
                self._signal_received.wait(timeout=self.interval)

    def run_task(self, db_task_result: DBTaskResult) -> None:
        """
        Run the given task, marking it as successful or failed.
        """
        try:
            self.running_task = True
            self.status.mark_running_task(str(db_task_result.id))
            task = db_task_result.task
            task_result = db_task_result.task_result

            backend_type = type(task.get_backend())

            task_started.send(sender=backend_type, task_result=task_result)
            if task.takes_context:
                return_value = task.call(
                    TaskContext(task_result=task_result),
                    *task_result.args,
                    **task_result.kwargs,
                )
            else:
                return_value = task.call(*task_result.args, **task_result.kwargs)

            # Setting the return and success value inside the error handling,
            # So errors setting it (eg JSON encode) can still be recorded
            db_task_result.set_successful(return_value)
        except BaseException as e:
            db_task_result.set_failed(e)

            try:
                sender = type(db_task_result.task.get_backend())
                task_result = db_task_result.task_result
            except (ImportError, SuspiciousOperation):
                logger.exception("Task id=%s failed unexpectedly", db_task_result.id)
            else:
                task_finished.send(
                    sender=sender,
                    task_result=task_result,
                )
        else:
            # Sent outside of the error handling, so an exception from a receiver
            # doesn't mark a task which has already run as failed.
            task_finished.send(
                sender=backend_type, task_result=db_task_result.task_result
            )
        finally:
            self.running_task = False
            self._run_tasks += 1
            self.status.mark_not_running_task()

    @staticmethod
    def _remove_last_match(items: list[str], needle: str) -> list[str]:
        matching_offsets = [
            offset
            for offset, item in enumerate(reversed(items), start=1)
            if item == needle
        ]

        if not matching_offsets:
            return items

        last_index = len(items) - matching_offsets[0]
        return [item for index, item in enumerate(items) if index != last_index]

    def _relinquish_task(self, claimed: DBTaskResult) -> None:
        # revert the changes made by the claim operation
        claim_field_names = {"started_at", "status"}
        retry_func = retry(retries=5)(claimed.save)

        claimed.refresh_from_db()
        for fn in claim_field_names:
            default = None
            f = claimed._meta.get_field(fn)
            if callable(func := getattr(f, "get_default", None)):
                default = func()
            setattr(claimed, fn, default)
        worker_ids = self._remove_last_match(claimed.worker_ids, self.worker_id)
        claimed.worker_ids = worker_ids
        claim_field_names.add("worker_ids")

        retry_func(update_fields=claim_field_names)


def valid_backend_name(val: str) -> str:
    try:
        backend = task_backends[val]
    except InvalidTaskBackend as e:
        raise ArgumentTypeError(str(e)) from e
    else:
        if not isinstance(backend, DatabaseBackend):
            raise ArgumentTypeError(f"Backend '{val}' is not a database backend")
    return val


def valid_interval(val: str) -> float:
    num = float(val)
    if not math.isfinite(num):
        raise ArgumentTypeError("Must be a finite floating point value")
    if num < 0:
        raise ArgumentTypeError("Must be zero or greater")
    return num


def valid_max_tasks(val: str) -> int:
    num = int(val)
    if num <= 0:
        raise ArgumentTypeError("Must be greater than zero")
    return num


def validate_fd(val: str) -> int:
    fd = int(val)
    try:
        os.fstat(fd)
    except OSError as e:
        raise ArgumentTypeError(str(e)) from None
    return fd


def validate_worker_id(val: str) -> str:
    if not val:
        raise ArgumentTypeError("Worker id must not be empty")
    if len(val) > 64:
        raise ArgumentTypeError("Worker ids must be shorter than 64 characters")
    return val


class Command(BaseCommand):
    help = "Run a database background worker"

    def add_arguments(self, parser: ArgumentParser) -> None:
        # Distinguish omitted verbosity from an explicit --verbosity=1.
        parser.set_defaults(verbosity=None)
        parser.add_argument(
            "--queue-name",
            nargs="?",
            default=DEFAULT_TASK_QUEUE_NAME,
            type=str,
            help="The queues to process. Separate multiple with a comma. To process all queues, use '*' (default: %(default)r)",
        )
        parser.add_argument(
            "--exclude-queues",
            nargs="?",
            default="",
            type=str,
            help="Queues to exclude. Separate multiple with a comma.",
        )
        parser.add_argument(
            "--interval",
            nargs="?",
            default=1,
            type=valid_interval,
            help="The interval (in seconds) to wait, when there are no tasks in the queue, before checking for tasks again (default: %(default)r)",
        )
        parser.add_argument(
            "--batch",
            action="store_true",
            help="Process all outstanding tasks, then exit. Can be used in combination with --max-tasks.",
        )
        parser.add_argument(
            "--reload",
            action=BooleanOptionalAction,
            default=settings.DEBUG,
            help="Reload the worker on code changes. Not recommended for production as tasks may not be stopped cleanly (default: DEBUG)",
        )
        parser.add_argument(
            "--backend",
            nargs="?",
            default=DEFAULT_TASK_BACKEND_ALIAS,
            type=valid_backend_name,
            dest="backend_name",
            help="The backend to operate on (default: %(default)r)",
        )
        parser.add_argument(
            "--no-startup-delay",
            action="store_false",
            dest="startup_delay",
            help="Don't add a small delay at startup.",
        )
        parser.add_argument(
            "--max-tasks",
            nargs="?",
            default=None,
            type=valid_max_tasks,
            help="If provided, the maximum number of tasks the worker will execute before exiting.",
        )
        parser.add_argument(
            "--worker-id",
            nargs="?",
            type=validate_worker_id,
            help="Worker id. MUST be unique across worker pool (default: auto-generate)",
            default=get_random_string(32),
        )
        parser.add_argument(
            "--lock-file",
            nargs="?",
            default=None,
            type=Path,
            help="If provided, hold a lock on this file while the worker is running. Can be used with the db_worker_healthcheck command.",
        )
        parser.add_argument(
            "--s6-notify-fd",
            nargs="?",
            default=None,
            type=validate_fd,
            help="File descriptor for S6's notification channel.",
        )

    def configure_logging(self, verbosity: int | None) -> None:
        tasks_logger = logging.getLogger(TASKS_LOGGER)

        if verbosity == 0:
            log_level = logging.CRITICAL
        elif verbosity is None or verbosity == 1:
            log_level = logging.INFO
        else:
            log_level = logging.DEBUG

        for configured_logger in [tasks_logger, logger]:
            if verbosity is not None or configured_logger.level == logging.NOTSET:
                configured_logger.setLevel(log_level)

        # If no handler is configured, the logs won't show,
        # regardless of the set level.
        if not tasks_logger.hasHandlers():
            tasks_logger.addHandler(logging.StreamHandler(self.stdout))

        if not logger.hasHandlers():
            logger.addHandler(logging.StreamHandler(self.stdout))

    def handle(
        self,
        *,
        verbosity: int | None,
        queue_name: str,
        interval: float,
        batch: bool,
        backend_name: str,
        startup_delay: bool,
        reload: bool,
        max_tasks: int | None,
        worker_id: str,
        exclude_queues: str,
        lock_file: Path | None,
        s6_notify_fd: int | None,
        **options: dict,
    ) -> None:
        self.configure_logging(verbosity)

        if reload and batch:
            logger.warning(
                "Warning: --reload and --batch cannot be specified together. Disabling autoreload."
            )
            reload = False

        queue_names = queue_name.split(",")
        excluded_queue_names = exclude_queues.split(",") if exclude_queues else []

        if excluded_queue_names and "*" not in queue_names:
            raise CommandError("--exclude-queues can only be used with --queue-name=*")

        reload_child = "true" == os.environ.get(DJANGO_AUTORELOAD_ENV)
        if reload and not reload_child:
            try:
                run_with_reloader(lambda: None)
            finally:
                if lock_file is not None and lock_file.exists():
                    with lock_file.open("ab") as f:
                        can_unlink = locks.lock(f, locks.LOCK_EX | locks.LOCK_NB)
                    if can_unlink:
                        lock_file.unlink(missing_ok=True)
            return

        worker = Worker(
            queue_names=queue_names,
            interval=interval,
            batch=batch,
            backend_name=backend_name,
            startup_delay=startup_delay,
            max_tasks=max_tasks,
            worker_id=worker_id,
            excluded_queue_names=excluded_queue_names,
            lock_file=lock_file,
            s6_notify_fd=s6_notify_fd,
        )

        worker.configure_signals(reloader=reload and reload_child)
        if reload:
            run_with_reloader(worker.run)
        else:
            worker.run()
