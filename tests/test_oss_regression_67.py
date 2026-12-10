from unittest import addModuleCleanup

import django
from django.conf import settings
from django.test import TransactionTestCase
from django.test.runner import DiscoverRunner


def setUpModule() -> None:
    if settings.configured:
        return

    # Standalone pytest runs need the setup normally supplied by manage.py test.
    from tests import settings_fast

    settings.configure(
        **{key: value for key, value in vars(settings_fast).items() if key.isupper()}
    )
    django.setup()
    runner = DiscoverRunner(verbosity=0)
    addModuleCleanup(runner.teardown_databases, runner.setup_databases())


class TaskStartedReceiverTest(TransactionTestCase):
    def test_receiver_failure_requeues_the_task(self) -> None:
        from django_tasks_db import compat
        from django_tasks_db.management.commands.db_worker import Worker
        from tests.tasks import calculate_meaning_of_life

        def run_worker(worker_id: str) -> None:
            Worker(
                queue_names=["default"],
                interval=0,
                batch=True,
                backend_name="default",
                startup_delay=False,
                max_tasks=1,
                worker_id=worker_id,
                excluded_queue_names=[],
                lock_file=None,
                s6_notify_fd=None,
            ).run()

        error = ConnectionError("Receiver failed")

        def failing_receiver(**kwargs: object) -> None:
            raise error

        result = calculate_meaning_of_life.enqueue()
        raised = None
        compat.task_started.connect(failing_receiver, weak=False)
        try:
            run_worker("first")
        except ConnectionError as exc:
            raised = exc
        finally:
            compat.task_started.disconnect(failing_receiver)

        result.refresh()
        assert result.status == compat.TaskResultStatus.READY
        assert result.attempts == 0
        assert result.started_at is None
        assert result.finished_at is None
        assert result.errors == []
        assert raised is error

        run_worker("second")
        result.refresh()
        assert result.status == compat.TaskResultStatus.SUCCESSFUL
        assert result.return_value == 42
        assert result.worker_ids == ["second"]
