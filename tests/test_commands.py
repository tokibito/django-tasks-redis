"""
Tests for management commands.
"""

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.tasks.base import TaskResultStatus

from django_tasks_redis import executor
from tests import tasks as test_tasks

# On Windows os.kill() does not deliver SIGTERM or SIGINT to a handler: any
# signal other than CTRL_C_EVENT / CTRL_BREAK_EVENT terminates the process
# outright, so a run of these tests there looks like a hang, not a failure.
# The tasks in tests/tasks.py that signal the process are used here only.
posix_signals = pytest.mark.skipif(
    sys.platform == "win32",
    reason="os.kill() cannot deliver a signal to the test process on Windows",
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.django_db
class TestRunRedisTasksCommand:
    """Tests for run_redis_tasks management command."""

    def test_run_redis_tasks_empty(self, clean_redis):
        """Test running when no tasks available."""
        out = StringIO()
        call_command("run_redis_tasks", stdout=out)

        output = out.getvalue()
        assert "Starting Redis task worker" in output
        assert "No tasks available" in output

    def test_run_redis_tasks_with_tasks(self, clean_redis):
        """Test running with tasks available."""
        from tests.tasks import simple_task

        simple_task.enqueue(1, 2)
        simple_task.enqueue(3, 4)

        out = StringIO()
        call_command("run_redis_tasks", stdout=out)

        output = out.getvalue()
        assert "Starting Redis task worker" in output
        assert "SUCCESSFUL" in output
        assert "Processed 2 task(s)" in output

    def test_run_redis_tasks_max_tasks(self, clean_redis):
        """Test running with max-tasks limit."""
        from tests.tasks import simple_task

        simple_task.enqueue(1, 1)
        simple_task.enqueue(2, 2)
        simple_task.enqueue(3, 3)

        out = StringIO()
        call_command("run_redis_tasks", max_tasks=2, stdout=out)

        output = out.getvalue()
        assert "Reached max tasks limit (2)" in output
        assert "Processed 2 task(s)" in output

    def test_run_redis_tasks_queue_filter(self, clean_redis):
        """Test running with queue filter."""
        out = StringIO()
        call_command("run_redis_tasks", queue_name="emails", stdout=out)

        output = out.getvalue()
        assert "Queue: emails" in output

    def test_run_redis_tasks_with_failing_task(self, clean_redis):
        """Test running with a failing task."""
        from tests.tasks import failing_task

        failing_task.enqueue()

        out = StringIO()
        call_command("run_redis_tasks", stdout=out)

        output = out.getvalue()
        assert "FAILED" in output


@posix_signals
@pytest.mark.django_db
class TestRunRedisTasksGracefulShutdown:
    """The command's reaction to a signal the process receives."""

    def test_running_task_finishes_before_shutdown(self, clean_redis):
        """A task running when SIGTERM arrives is not interrupted."""
        from tests.tasks import shutdown_signal_task, simple_task

        signal_result = shutdown_signal_task.enqueue()
        simple_task.enqueue(1, 2)

        call_command("run_redis_tasks", stdout=StringIO())

        task_data = executor.get_task_by_id(signal_result.id)
        assert task_data["status"] == TaskResultStatus.SUCCESSFUL
        assert json.loads(task_data["return_value_json"]) == "sent SIGTERM"

    def test_no_new_task_is_started_after_signal(self, redis_backend, clean_redis):
        """Queued tasks are left untouched after a shutdown signal."""
        from tests.tasks import shutdown_signal_task, simple_task

        shutdown_signal_task.enqueue()
        next_result = simple_task.enqueue(1, 2)

        call_command("run_redis_tasks", stdout=StringIO())

        assert executor.get_task_by_id(next_result.id)["status"] == (
            TaskResultStatus.READY
        )
        # Its message was never read, so it is not pending for anyone.
        assert executor.fetch_task(worker_id="next-worker")["task_id"] == (
            next_result.id
        )

    def test_shutdown_is_reported(self, clean_redis):
        """The shutdown is reported on stdout."""
        from tests.tasks import shutdown_signal_task

        shutdown_signal_task.enqueue()

        out = StringIO()
        call_command("run_redis_tasks", stdout=out)
        output = out.getvalue()

        assert "Received SIGTERM" in output
        assert "Shutdown complete" in output
        assert "Processed 1 task(s)" in output

    def test_sigint_also_shuts_down_gracefully(self, clean_redis):
        """SIGINT is handled like SIGTERM, without a KeyboardInterrupt."""
        from tests.tasks import shutdown_signal_task, simple_task

        signal_result = shutdown_signal_task.enqueue(signal_name="SIGINT")
        next_result = simple_task.enqueue(1, 2)

        out = StringIO()
        call_command("run_redis_tasks", stdout=out)

        assert executor.get_task_by_id(signal_result.id)["status"] == (
            TaskResultStatus.SUCCESSFUL
        )
        assert executor.get_task_by_id(next_result.id)["status"] == (
            TaskResultStatus.READY
        )
        assert "Received SIGINT" in out.getvalue()

    def test_continuous_mode_stops_waiting_on_signal(self, clean_redis):
        """The blocking read is left as soon as a shutdown is requested."""
        pid = os.getpid()
        timer = threading.Timer(0.3, lambda: os.kill(pid, signal.SIGTERM))
        timer.daemon = True
        timer.start()

        started = time.monotonic()
        try:
            call_command(
                "run_redis_tasks",
                continuous=True,
                interval=60,
                stdout=StringIO(),
            )
        finally:
            timer.cancel()
        elapsed = time.monotonic() - started

        # The default REDIS_BLOCK_TIMEOUT is 5 seconds; the wait is taken in
        # one second steps so the signal is noticed within about one.
        assert elapsed < 3

    def test_task_can_check_shutdown_state(self, clean_redis):
        """Task functions can stop early with is_shutdown_requested()."""
        from tests.tasks import shutdown_aware_task

        result = shutdown_aware_task.enqueue(iterations=100)

        call_command("run_redis_tasks", stdout=StringIO())

        task_data = executor.get_task_by_id(result.id)
        assert task_data["status"] == TaskResultStatus.SUCCESSFUL
        assert json.loads(task_data["return_value_json"]) < 100


@pytest.mark.django_db
class TestRunRedisTasksWorkerProcess:
    """
    The shutdown path through a real worker process, on every platform.

    The tests above signal the test process itself, which Windows cannot do.
    Here the worker is a child process and the signal is what a supervisor
    sends there: SIGTERM on POSIX, and on Windows Ctrl-Break to a process
    group of its own, the way a service manager that starts the worker with
    CREATE_NEW_PROCESS_GROUP stops it. Ctrl-C cannot be used in a test: the
    event would reach the pytest process, which shares the console.
    """

    def start_worker(self):
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "tests.settings",
            # The output is read after the child exits, but a crash before
            # then must not lose what was written so far.
            "PYTHONUNBUFFERED": "1",
        }
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        return subprocess.Popen(
            [sys.executable, "-m", "django", "run_redis_tasks", "--continuous"],
            cwd=PROJECT_ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            **kwargs,
        )

    def wait_until_running(self, child, task_id, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if executor.get_task_by_id(task_id)["status"] == TaskResultStatus.RUNNING:
                return
            if child.poll() is not None:
                output, _ = child.communicate()
                pytest.fail(f"Worker exited with {child.returncode} early:\n{output}")
            time.sleep(0.05)
        pytest.fail(f"Task {task_id} was not started within {timeout} seconds")

    def test_supervisor_signal_finishes_the_running_task(self, clean_redis):
        """The signal a supervisor sends lets the running task finish first."""
        from tests.tasks import slow_task

        if sys.platform == "win32":
            sig, expected_name = signal.CTRL_BREAK_EVENT, "SIGBREAK"
        else:
            sig, expected_name = signal.SIGTERM, "SIGTERM"

        result = slow_task.enqueue(seconds=2)

        child = self.start_worker()
        try:
            self.wait_until_running(child, result.id)
            child.send_signal(sig)
            output, _ = child.communicate(timeout=30)
        except BaseException:
            child.kill()
            child.communicate()
            raise

        assert child.returncode == 0, output
        assert f"Received {expected_name}" in output
        assert "Shutdown complete" in output
        assert "Processed 1 task(s)" in output
        assert executor.get_task_by_id(result.id)["status"] == (
            TaskResultStatus.SUCCESSFUL
        )


@pytest.mark.django_db
class TestRunRedisTasksGracefulShutdownOptions:
    """Handler installation and the startup report, no signal sent."""

    def test_signal_handlers_are_restored(self, clean_redis):
        """The original signal handlers are restored after the command."""
        original_term = signal.getsignal(signal.SIGTERM)
        original_int = signal.getsignal(signal.SIGINT)

        call_command("run_redis_tasks", stdout=StringIO())

        assert signal.getsignal(signal.SIGTERM) is original_term
        assert signal.getsignal(signal.SIGINT) is original_int

    def test_handler_is_installed_while_task_runs(self, clean_redis):
        """The graceful shutdown handler is active during task execution."""
        from tests.tasks import record_sigterm_handler_task

        original_term = signal.getsignal(signal.SIGTERM)
        test_tasks.recorded_sigterm_handler = None

        record_sigterm_handler_task.enqueue()
        call_command("run_redis_tasks", stdout=StringIO())

        assert test_tasks.recorded_sigterm_handler is not None
        assert test_tasks.recorded_sigterm_handler is not original_term

    def test_no_graceful_shutdown_option_skips_handlers(self, clean_redis):
        """--no-graceful-shutdown leaves the signal handlers untouched."""
        from tests.tasks import record_sigterm_handler_task

        original_term = signal.getsignal(signal.SIGTERM)
        test_tasks.recorded_sigterm_handler = None

        record_sigterm_handler_task.enqueue()
        out = StringIO()
        call_command("run_redis_tasks", no_graceful_shutdown=True, stdout=out)

        assert test_tasks.recorded_sigterm_handler is original_term
        assert "Graceful shutdown: disabled" in out.getvalue()

    def test_shutdown_timeout_is_reported(self, clean_redis):
        """The configured shutdown timeout is reported on startup."""
        out = StringIO()
        call_command("run_redis_tasks", shutdown_timeout=30.0, stdout=out)

        assert "Graceful shutdown: enabled (timeout=30.0s)" in out.getvalue()

    def test_unlimited_timeout_is_reported(self, clean_redis):
        out = StringIO()
        call_command("run_redis_tasks", stdout=out)

        assert "Graceful shutdown: enabled (timeout=unlimited)" in out.getvalue()


@pytest.mark.django_db
class TestPurgeCompletedRedisTasksCommand:
    """Tests for purge_completed_redis_tasks management command."""

    def test_purge_dry_run(self, clean_redis):
        """Test purge with dry-run option."""
        out = StringIO()
        call_command("purge_completed_redis_tasks", dry_run=True, stdout=out)

        output = out.getvalue()
        assert "DRY RUN" in output
        assert "Would delete" in output

    def test_purge_completed_tasks(self, redis_backend, clean_redis):
        """Test purging completed tasks."""
        from datetime import timedelta

        from django.utils import timezone

        from django_tasks_redis import executor
        from django_tasks_redis.utils import get_result_key, serialize_datetime
        from tests.tasks import simple_task

        # Enqueue and run a task
        result = simple_task.enqueue(1, 2)
        executor.run_task_by_id(result.id)

        # Modify finished_at to be old
        client = redis_backend.get_client()
        result_key = get_result_key(
            redis_backend.key_prefix, redis_backend.alias, result.id
        )
        old_time = timezone.now() - timedelta(days=10)
        client.hset(result_key, "finished_at", serialize_datetime(old_time))

        out = StringIO()
        call_command("purge_completed_redis_tasks", days=7, stdout=out)

        output = out.getvalue()
        assert "Deleted 1 task(s)" in output

    def test_purge_completed_tasks_with_task_path(self, redis_backend, clean_redis):
        """--task-path deletes only that task path's results."""
        from datetime import timedelta

        from django.utils import timezone

        from django_tasks_redis import executor
        from django_tasks_redis.utils import get_result_key, serialize_datetime
        from tests.tasks import email_task, simple_task

        simple_result = simple_task.enqueue(1, 2)
        email_result = email_task.enqueue("a@example.com", "Hello", "Body")
        executor.run_task_by_id(simple_result.id)
        executor.run_task_by_id(email_result.id)

        client = redis_backend.get_client()
        old_time = timezone.now() - timedelta(days=10)
        for result in (simple_result, email_result):
            client.hset(
                get_result_key(
                    redis_backend.key_prefix, redis_backend.alias, result.id
                ),
                "finished_at",
                serialize_datetime(old_time),
            )

        out = StringIO()
        call_command(
            "purge_completed_redis_tasks",
            days=7,
            task_path="tests.tasks.simple_task",
            stdout=out,
        )

        assert "Deleted 1 task(s)" in out.getvalue()
        assert executor.get_task_by_id(simple_result.id) is None
        assert executor.get_task_by_id(email_result.id) is not None

    def test_purge_uses_the_configured_batch_size_by_default(self, clean_redis):
        """Without --batch-size the REDIS_SCAN_BATCH_SIZE setting applies."""
        from unittest import mock

        with mock.patch(
            "django_tasks_redis.executor.purge_completed_tasks", return_value=0
        ) as purge:
            call_command("purge_completed_redis_tasks", stdout=StringIO())

        assert purge.call_args.kwargs["batch_size"] is None

    def test_purge_honours_batch_size(self, redis_backend, clean_redis):
        """--batch-size changes how tasks are read, not what is deleted."""
        from datetime import timedelta

        from django.utils import timezone

        from django_tasks_redis import executor
        from django_tasks_redis.utils import get_result_key, serialize_datetime
        from tests.tasks import simple_task

        client = redis_backend.get_client()
        old_time = timezone.now() - timedelta(days=10)
        for numbers in ((1, 1), (2, 2), (3, 3)):
            result = simple_task.enqueue(*numbers)
            executor.run_task_by_id(result.id)
            client.hset(
                get_result_key(
                    redis_backend.key_prefix, redis_backend.alias, result.id
                ),
                "finished_at",
                serialize_datetime(old_time),
            )

        out = StringIO()
        call_command("purge_completed_redis_tasks", days=7, batch_size=1, stdout=out)

        assert "Deleted 3 task(s)" in out.getvalue()

    def test_purge_with_status_filter(self, clean_redis):
        """Test purge with status filter."""
        out = StringIO()
        call_command(
            "purge_completed_redis_tasks",
            statuses=["SUCCESSFUL"],
            dry_run=True,
            stdout=out,
        )

        output = out.getvalue()
        assert "Statuses: SUCCESSFUL" in output


@pytest.mark.django_db
class TestRebuildRedisStatusIndexCommand:
    """Tests for rebuild_redis_status_index management command."""

    def test_rebuild_indexes_the_stored_results(self, redis_backend, clean_redis):
        """Results stored without the index are counted once it is rebuilt."""
        from django_tasks_redis.utils import get_status_index_built_key

        test_tasks.simple_task.enqueue(1, 1)
        test_tasks.simple_task.enqueue(2, 2)
        client = redis_backend.get_client()
        index_keys = [
            key
            for key in client.keys(f"{redis_backend.key_prefix}:*")
            if "status_index" in key
        ]
        client.delete(*index_keys)
        redis_backend._status_index_built = False

        out = StringIO()
        call_command("rebuild_redis_status_index", stdout=out)

        output = out.getvalue()
        assert "Rebuilding the status index of backend: default" in output
        assert "Indexed 2 task(s)" in output
        assert client.exists(
            get_status_index_built_key(redis_backend.key_prefix, redis_backend.alias)
        )
        assert executor.get_task_counts()[TaskResultStatus.READY] == 2

    def test_rebuild_honours_batch_size(self, redis_backend, clean_redis):
        """The batch size is handed to the backend."""
        from unittest import mock

        with mock.patch.object(
            type(redis_backend), "rebuild_status_index", return_value=0
        ) as rebuild:
            call_command("rebuild_redis_status_index", batch_size=7, stdout=StringIO())

        rebuild.assert_called_once_with(batch_size=7)


class TestCommandHelp:
    """Tests for the --help output of the management commands."""

    COMMANDS = {
        "run_redis_tasks": "Run a worker to process Redis tasks",
        "purge_completed_redis_tasks": (
            "Delete completed Redis tasks older than specified days"
        ),
        "rebuild_redis_status_index": (
            "Rebuild the status index the task counts are read from"
        ),
    }

    @pytest.mark.parametrize("name", COMMANDS)
    def test_help_shows_the_description(self, name):
        """--help prints the usage text instead of raising (#54)."""
        from django.core.management import load_command_class

        command = load_command_class("django_tasks_redis", name)
        help_text = command.create_parser("manage.py", name).format_help()

        assert self.COMMANDS[name] in help_text
        assert "--backend" in help_text


# What --workers runs in place of the real command here: a process that exits
# with the code it is given. test_supervisor.py covers the supervisor itself
# and tests/test_workers.py the real workers.
STUB_WORKER = "import sys; sys.exit(int(sys.argv[1]))"


def stub_worker(code):
    return [sys.executable, "-c", STUB_WORKER, str(code)]


@pytest.mark.django_db
class TestRunRedisTasksWorkers:
    """The --workers option: what the command checks, and what it passes on."""

    def run_workers(self, code=0, **options):
        from unittest import mock

        out = StringIO()
        with mock.patch(
            "django_tasks_redis.supervisor.worker_arguments",
            return_value=stub_worker(code),
        ):
            call_command("run_redis_tasks", stdout=out, stderr=out, **options)
        return out.getvalue()

    def test_workers_must_be_positive(self):
        from django.core.management.base import CommandError

        with pytest.raises(CommandError, match="--workers must be at least 1"):
            call_command("run_redis_tasks", workers=0, stdout=StringIO())

    def test_one_worker_is_the_command_itself(self, clean_redis):
        """The default is the single process the command has always been."""
        from tests.tasks import simple_task

        result = simple_task.enqueue(1, 2)
        out = StringIO()

        call_command("run_redis_tasks", workers=1, stdout=out)

        output = out.getvalue()
        assert "Starting Redis task worker:" in output
        assert "Workers:" not in output
        assert executor.get_task_by_id(result.id)["status"] == (
            TaskResultStatus.SUCCESSFUL
        )

    def test_the_workers_are_the_command_run_again(self):
        output = self.run_workers(workers=2)

        assert "Workers: 2" in output
        assert "Worker 1 started" in output
        assert "Worker 2 started" in output
        assert "Every worker has exited." in output
        # The parent supervises; it does not run tasks itself.
        assert "Starting Redis task worker:" not in output

    def test_the_workers_exit_codes_become_the_commands(self):
        with pytest.raises(SystemExit) as exc_info:
            self.run_workers(code=4, workers=2, empty_exit_code=4)
        assert exc_info.value.code == 4

        with pytest.raises(SystemExit) as exc_info:
            self.run_workers(code=1, workers=2, failed_exit_code=1)
        assert exc_info.value.code == 1

    def test_a_normal_exit_of_every_worker_exits_normally(self):
        self.run_workers(code=0, workers=2, empty_exit_code=4, failed_exit_code=1)

    @posix_signals
    def test_continuous_restarts_the_workers_until_a_signal(self):
        def stop():
            time.sleep(1)
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=stop, daemon=True).start()
        output = self.run_workers(workers=2, continuous=True)

        assert "Workers that exit are restarted." in output
        assert "; restarting." in output
        assert "Received SIGTERM: stopping" in output
        assert "Shutdown complete: every worker exited." in output


@pytest.mark.django_db
class TestRunRedisTasksThreads:
    """
    The --threads option: tasks run in executor threads inside one worker.

    The pool on its own is tested in tests/test_threads.py, and the broker's
    exclude= in tests/test_brokers.py.
    """

    def run_worker(self, **options):
        out = StringIO()
        call_command("run_redis_tasks", stdout=out, stderr=out, **options)
        return out.getvalue()

    def test_threads_must_be_positive(self):
        from django.core.management.base import CommandError

        with pytest.raises(CommandError, match="--threads must be at least 1"):
            call_command("run_redis_tasks", threads=0, stdout=StringIO())

    def test_one_thread_is_the_worker_itself(self, clean_redis):
        from tests.tasks import simple_task

        result = simple_task.enqueue(1, 2)

        output = self.run_worker(threads=1)

        assert "Threads:" not in output
        task_data = executor.get_task_by_id(result.id)
        (worker_id,) = json.loads(task_data["worker_ids_json"])
        assert not re.search(r"-t\d+$", worker_id)

    def test_tasks_run_at_the_same_time(self, clean_redis):
        """Three tasks that each wait for the other two can only pass together."""
        import threading

        from tests.tasks import barrier_task

        test_tasks.barrier = threading.Barrier(3, timeout=10)
        try:
            results = [barrier_task.enqueue() for _ in range(3)]
            output = self.run_worker(threads=3)
        finally:
            test_tasks.barrier = None

        assert "  Threads: 3" in output
        assert "Processed 3 task(s)" in output
        for result in results:
            assert executor.get_task_by_id(result.id)["status"] == (
                TaskResultStatus.SUCCESSFUL
            )

    def test_each_thread_records_its_own_worker_id(self, clean_redis):
        import threading

        from tests.tasks import barrier_task

        test_tasks.barrier = threading.Barrier(2, timeout=10)
        try:
            results = [barrier_task.enqueue() for _ in range(2)]
            self.run_worker(threads=2)
        finally:
            test_tasks.barrier = None

        worker_ids = [
            json.loads(executor.get_task_by_id(r.id)["worker_ids_json"])[0]
            for r in results
        ]
        suffixes = sorted(worker_id.rsplit("-", 1)[1] for worker_id in worker_ids)
        assert suffixes == ["t1", "t2"]
        # One process, one consumer: the prefix is the same worker id.
        assert len({worker_id.rsplit("-", 1)[0] for worker_id in worker_ids}) == 1

    def test_max_tasks_counts_the_tasks_handed_out(self, clean_redis):
        from tests.tasks import simple_task

        results = [simple_task.enqueue(i, i) for i in range(5)]

        output = self.run_worker(threads=2, max_tasks=3)

        statuses = [executor.get_task_by_id(r.id)["status"] for r in results]
        assert statuses.count(TaskResultStatus.SUCCESSFUL) == 3
        assert statuses.count(TaskResultStatus.READY) == 2
        assert "Reached max tasks limit (3), stopping" in output
        assert "Processed 3 task(s)" in output

    def test_failures_are_counted_across_threads(self, clean_redis):
        from tests.tasks import failing_task, simple_task

        failing_task.enqueue()
        failing_task.enqueue()
        simple_task.enqueue(1, 2)

        output = self.run_worker(threads=3)

        assert "Processed 3 task(s)" in output
        assert "Tasks failed: 2" in output

    def test_failed_exit_code_is_honoured(self, clean_redis):
        from tests.tasks import failing_task

        failing_task.enqueue()

        with pytest.raises(SystemExit) as exc_info:
            self.run_worker(threads=2, failed_exit_code=3)

        assert exc_info.value.code == 3

    def test_output_ends_after_the_last_task(self, clean_redis):
        from tests.tasks import slow_task

        slow_task.enqueue(0.3)

        output = self.run_worker(threads=2)

        assert output.index("Processed task") < output.index(
            "No tasks available, exiting"
        )

    def test_a_running_message_is_not_served_again(self, redis_backend, clean_redis):
        """
        The message a thread holds is pending for the same consumer.

        The worker keeps polling while the task runs; the task sees its own
        message still pending and delivered once, neither acknowledged as
        RUNNING nor touched by a history read.
        """
        from tests.tasks import report_own_message_task

        result = report_own_message_task.enqueue()

        output = self.run_worker(threads=2)

        assert output.count("Processed task") == 1
        task_data = executor.get_task_by_id(result.id)
        assert task_data["status"] == TaskResultStatus.SUCCESSFUL
        assert json.loads(task_data["return_value_json"]) == [1]
        assert (
            redis_backend.get_client().xpending(
                get_stream_key(redis_backend), redis_backend.consumer_group
            )["pending"]
            == 0
        )

    def test_the_sweep_leaves_the_running_tasks_alone(
        self, redis_backend, clean_redis, monkeypatch
    ):
        """A task running past the claim timeout is not handed back mid-run."""
        from tests.tasks import slow_task

        result = slow_task.enqueue(1)
        monkeypatch.setattr(redis_backend, "claim_timeout", 0.1)

        output = self.run_worker(threads=2, claim_interval=0.2)

        assert "Claimed" not in output
        task_data = executor.get_task_by_id(result.id)
        assert task_data["status"] == TaskResultStatus.SUCCESSFUL
        assert len(json.loads(task_data["worker_ids_json"])) == 1

    @posix_signals
    def test_running_tasks_finish_before_shutdown(self, clean_redis):
        from tests.tasks import shutdown_signal_task, simple_task, slow_task

        slow_result = slow_task.enqueue(1)
        shutdown_signal_task.enqueue()
        queued = [simple_task.enqueue(i, i) for i in range(3)]

        output = self.run_worker(threads=2, continuous=True)

        assert "Received SIGTERM" in output
        assert executor.get_task_by_id(slow_result.id)["status"] == (
            TaskResultStatus.SUCCESSFUL
        )
        for result in queued:
            assert executor.get_task_by_id(result.id)["status"] == (
                TaskResultStatus.READY
            )

    def test_system_exit_in_a_task_ends_the_worker_as_inline(
        self, redis_backend, clean_redis
    ):
        """
        The task stays RUNNING with its message pending, for the sweep.

        Inline, SystemExit from task code ends the worker the same way.
        """
        from tests.tasks import exit_task, slow_task

        slow_result = slow_task.enqueue(0.5)
        exit_result = exit_task.enqueue()

        with pytest.raises(SystemExit) as exc_info:
            self.run_worker(threads=2)

        assert exc_info.value.code == 3
        # The other thread's task finished first.
        assert executor.get_task_by_id(slow_result.id)["status"] == (
            TaskResultStatus.SUCCESSFUL
        )
        assert executor.get_task_by_id(exit_result.id)["status"] == (
            TaskResultStatus.RUNNING
        )
        broker = redis_backend.broker
        assert broker.claim_stale_messages("next-worker", claim_timeout=0) == 1
        assert executor.get_task_by_id(exit_result.id)["status"] == (
            TaskResultStatus.READY
        )


def get_stream_key(backend):
    from django_tasks_redis.utils import get_priority_stream_key

    return get_priority_stream_key(
        backend.key_prefix, backend.alias, "default", "normal"
    )
