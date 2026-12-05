"""
Management command to run Redis task worker.

The worker receives from the backend's broker, runs the task each message
names, and acknowledges the message. It is the same loop `run_database_tasks`
runs against a pull broker in django-database-task, with the same graceful
shutdown: on SIGTERM or SIGINT (or Ctrl-Break, on Windows) no new task is
started, the running one is finished and its result written, and the process
exits.

The exit code the process leaves behind is 0 by default, so existing cron
lines and Kubernetes `Job`s see no change. `--empty-exit-code` and
`--failed-exit-code` opt in to scheduler-friendly codes a JP1, Hinemos,
Rundeck, cron or systemd timer can branch on; both default to 0 and are
clamped to 0–255, the range the operating system actually reports.
"""

import argparse
import functools
import logging
import sys
import threading
from contextlib import ExitStack
from time import monotonic

from django.core.management.base import BaseCommand, CommandError
from django.tasks import task_backends
from django.tasks.base import TaskResultStatus
from django.utils.translation import gettext as _

from django_tasks_redis.backends import task_log_fields
from django_tasks_redis.shutdown import GracefulShutdown, signal_name
from django_tasks_redis.supervisor import worker_log_fields
from django_tasks_redis.threads import ExecutorThreads
from django_tasks_redis.utils import generate_worker_id

logger = logging.getLogger("django_tasks_redis")

#: How long the main thread waits for an executor thread to report back
#: before looking at the shutdown flag and the streams again. A result wakes
#: it at once; this only bounds the wait.
COLLECT_WAIT = 1.0

#: What an executor thread reports for a broker message it could not even
#: start the task of. The message stays pending, as it does inline.
MESSAGE_FAILED = "failed"


def _exit_code_argument(value):
    """Parse an exit-code option, rejecting what a shell cannot report."""
    try:
        code = int(value)
    except ValueError:
        # ArgumentTypeError is what argparse turns into a parser error
        # (exit code 2); a CommandError would escape run_from_argv()
        # uncaught as a traceback.
        raise argparse.ArgumentTypeError(
            f"Exit codes must be whole numbers, not {value!r}"
        ) from None
    if not 0 <= code <= 255:
        raise argparse.ArgumentTypeError(
            f"Exit codes must be between 0 and 255, not {code}"
        )
    return code


class Command(BaseCommand):
    @property
    def help(self) -> str:
        # argparse formats the description and the option help with a regex,
        # which a lazy string cannot go through, so every string here is
        # translated when the parser is built rather than at import time (#54).
        return _("Run a worker to process Redis tasks")

    def add_arguments(self, parser):
        parser.add_argument(
            "--queue",
            dest="queue_name",
            default=None,
            help=_("Process only tasks from specific queue"),
        )
        parser.add_argument(
            "--backend",
            dest="backend_name",
            default="default",
            help=_("Backend name (default: default)"),
        )
        parser.add_argument(
            "--continuous",
            action="store_true",
            default=False,
            help=_("Run continuously (don't exit when queue is empty)"),
        )
        parser.add_argument(
            "--interval",
            type=float,
            default=1.0,
            help=_("Polling interval in seconds (default: 1.0)"),
        )
        parser.add_argument(
            "--max-tasks",
            type=int,
            default=0,
            help=_("Maximum number of tasks to process (0 = unlimited)"),
        )
        parser.add_argument(
            "--claim-interval",
            type=float,
            default=60.0,
            help=_("Stale task claim interval in seconds (default: 60.0)"),
        )
        parser.add_argument(
            "--workers",
            type=int,
            default=1,
            metavar="N",
            help=_(
                "Run this many worker processes from one command, each a "
                "copy of this command without --workers. With --continuous "
                "a worker that exits is replaced; without it the command "
                "exits when every worker has (default: 1)"
            ),
        )
        parser.add_argument(
            "--threads",
            type=int,
            default=1,
            metavar="M",
            help=_(
                "Run tasks in this many threads inside the worker. The task "
                "code must be thread-safe. The worker is still one consumer "
                "reading the streams (default: 1)"
            ),
        )
        parser.add_argument(
            "--shutdown-timeout",
            type=float,
            default=0.0,
            help=_(
                "Maximum seconds to wait for the running task after receiving "
                "SIGTERM/SIGINT before forcing exit (0=wait indefinitely, default: 0)"
            ),
        )
        parser.add_argument(
            "--no-graceful-shutdown",
            action="store_true",
            help=_(
                "Do not install SIGTERM/SIGINT handlers; the process is "
                "terminated immediately, even while a task is running"
            ),
        )
        parser.add_argument(
            "--empty-exit-code",
            type=_exit_code_argument,
            default=0,
            metavar="CODE",
            help=_(
                "Exit with this code when no task was processed, so a job "
                "scheduler can tell an idle run from a real one "
                "(0=exit normally, default: 0)"
            ),
        )
        parser.add_argument(
            "--failed-exit-code",
            type=_exit_code_argument,
            default=0,
            metavar="CODE",
            help=_(
                "Exit with this code when at least one task failed or could "
                "not be run. Takes precedence over --empty-exit-code "
                "(0=exit normally, default: 0)"
            ),
        )

    def handle(self, *args, **options):
        queue_name = options["queue_name"]
        backend_name = options["backend_name"]
        continuous = options["continuous"]
        interval = options["interval"]
        max_tasks = options["max_tasks"]
        claim_interval = options["claim_interval"]
        shutdown_timeout = options["shutdown_timeout"]
        graceful = not options["no_graceful_shutdown"]
        empty_exit_code = options["empty_exit_code"]
        failed_exit_code = options["failed_exit_code"]
        workers = options["workers"]
        threads = options["threads"]

        if workers < 1:
            raise CommandError("--workers must be at least 1")
        if threads < 1:
            raise CommandError("--threads must be at least 1")

        backend = task_backends[backend_name]

        if workers > 1:
            # The options are checked above so that a mistake is reported
            # once, here, rather than by every worker.
            self._supervise(options)
            return

        broker = backend.broker
        worker_id = generate_worker_id()
        worker_index = self._read_worker_index()

        # Counted here rather than returned from the loop because a task can
        # fail at several depths (the run itself, the broker message that
        # named it) and every one of them feeds the Worker finished record.
        # With --threads it is counted from several threads, hence the lock.
        self.tasks_failed = 0
        self._failures_lock = threading.Lock()

        logger.info(
            "Worker started: id=%s backend=%s",
            worker_id,
            backend_name,
            extra={
                "worker_id": worker_id,
                "backend_alias": backend_name,
                "queue_name": queue_name,
                "continuous": continuous,
                "threads": threads,
                **worker_log_fields(),
            },
        )

        # Waiting removes up to `interval` of latency per task. Only continuous
        # workers wait; a one-shot run exits as soon as the queue is empty.
        wait_seconds = (backend.block_timeout or 0) / 1000 if continuous else 0

        self.stdout.write(
            self.style.SUCCESS(f"Starting Redis task worker: {worker_id}")
        )
        if worker_index is not None:
            self.stdout.write(f"  Worker index: {worker_index}")
        if queue_name:
            self.stdout.write(f"  Queue: {queue_name}")
        self.stdout.write(f"  Backend: {backend_name}")
        self.stdout.write(f"  Continuous: {continuous}")
        if threads > 1:
            self.stdout.write(f"  Threads: {threads}")
        if graceful:
            timeout_label = (
                f"{shutdown_timeout}s" if shutdown_timeout > 0 else "unlimited"
            )
            self.stdout.write(f"  Graceful shutdown: enabled (timeout={timeout_label})")
        else:
            self.stdout.write("  Graceful shutdown: disabled")

        shutdown = GracefulShutdown(
            timeout=shutdown_timeout,
            on_signal=self._report_signal,
            # Signals are reported on stdout by the callback above.
            log_signals=False,
        )

        with ExitStack() as stack:
            if graceful:
                stack.enter_context(shutdown)
            # Callbacks run last-in first-out: the consumer is removed while
            # the broker is still open, then the broker is closed.
            stack.callback(broker.close)
            stack.callback(self._remove_consumer, broker, worker_id)
            loop_options = dict(
                shutdown=shutdown,
                backend=backend,
                broker=broker,
                queue_name=queue_name,
                worker_id=worker_id,
                continuous=continuous,
                interval=interval,
                wait_seconds=wait_seconds,
                max_tasks=max_tasks,
                claim_interval=claim_interval,
            )
            if threads > 1:
                executors = ExecutorThreads(threads, worker_id).start()
                # Registered last, so it runs first: the tasks in the threads
                # finish and acknowledge their messages before the consumer
                # is removed and the broker closed.
                stack.callback(executors.stop)
                tasks_processed = self._process_tasks_in_threads(
                    executors=executors, **loop_options
                )
            else:
                tasks_processed = self._process_tasks(**loop_options)

        if shutdown.is_set():
            self.stdout.write(
                self.style.WARNING("\nShutdown complete (no task was interrupted).")
            )

        exit_code = self._exit_code(tasks_processed, empty_exit_code, failed_exit_code)

        # The Worker finished record is what an operator greps for in a JSON
        # log stream: counts and the exit code stay attached as fields rather
        # than only being written to stdout. The message matches database-
        # task's verbatim, so a plain-text reader cannot tell the libraries
        # apart from the line alone.
        logger.info(
            "Worker finished: id=%s processed=%d failed=%d",
            worker_id,
            tasks_processed,
            self.tasks_failed,
            extra={
                "worker_id": worker_id,
                "backend_alias": backend_name,
                "queue_name": queue_name,
                "tasks_processed": tasks_processed,
                "tasks_failed": self.tasks_failed,
                "exit_code": exit_code,
                **worker_log_fields(),
            },
        )

        self.stdout.write(
            self.style.SUCCESS(f"Worker stopped. Processed {tasks_processed} task(s).")
        )

        # Mirrors django-database-task's run_database_tasks: the failure
        # count comes after the run's total line, so a terminal reader sees
        # how much ran before how much failed. The Worker finished log
        # record carries the same number for a JSON operator.
        if self.tasks_failed:
            self.stdout.write(self.style.ERROR(f"Tasks failed: {self.tasks_failed}"))

        if exit_code:
            sys.exit(exit_code)

    def _read_worker_index(self):
        """
        Read the worker index once, for every record this worker writes.

        A value that is not an index is reported and ignored rather than
        refused: it only labels the log records, and a worker that will
        not start over a label is worse than one that runs without it.
        """
        from django_tasks_redis.supervisor import (
            read_worker_index,
            set_worker_index,
        )

        try:
            index = read_worker_index()
        except ValueError as e:
            index = None
            logger.warning("Ignoring the worker index: %s", e)
            self.stdout.write(self.style.WARNING(f"Ignoring the worker index: {e}"))
        set_worker_index(index)
        return index

    def _supervise(self, options):
        """
        Run ``--workers`` copies of this command and wait for them.

        Each worker is this command run again without ``--workers``, so
        every other option reaches it unchanged, and it is exactly the
        single-process worker: its own worker id, its own consumer in the
        group, its own ``Worker started`` and ``Worker finished`` records.
        """
        from django_tasks_redis.supervisor import WorkerSupervisor, worker_arguments

        supervisor = WorkerSupervisor(
            worker_arguments(),
            options["workers"],
            restart=options["continuous"],
            graceful=not options["no_graceful_shutdown"],
            shutdown_timeout=options["shutdown_timeout"],
            empty_exit_code=options["empty_exit_code"],
            failed_exit_code=options["failed_exit_code"],
            stdout=self.stdout,
            style=self.style,
            verbosity=options["verbosity"],
        )
        exit_code = supervisor.run()
        if exit_code:
            sys.exit(exit_code)

    def _exit_code(self, tasks_processed, empty_exit_code, failed_exit_code):
        """
        Work out what to report to whatever started the worker.

        Both codes default to 0, which leaves the run indistinguishable from
        any other successful command — the behaviour before these options
        existed. A failure wins over an idle run: a broker message the
        worker could not run at all counts as a failure without adding to
        the processed count, so both conditions can hold at once, and the
        failure is the one worth waking someone for.
        """
        if self.tasks_failed and failed_exit_code:
            return failed_exit_code
        if not tasks_processed and empty_exit_code:
            return empty_exit_code
        return 0

    def _process_tasks(
        self,
        shutdown,
        backend,
        broker,
        queue_name,
        worker_id,
        continuous,
        interval,
        wait_seconds,
        max_tasks,
        claim_interval,
    ):
        tasks_processed = 0
        # No sweep on the first pass: the interval has to elapse first.
        next_claim = monotonic() + claim_interval

        while not shutdown.is_set():
            if monotonic() >= next_claim:
                next_claim = monotonic() + claim_interval
                self._claim_stale_messages(broker, worker_id)

            try:
                messages = broker.receive(
                    queue_name=queue_name,
                    max_messages=1,
                    wait_seconds=wait_seconds,
                    worker_id=worker_id,
                )
            except Exception:
                # No task is named yet, so the record carries the worker's own
                # context, the same set as Worker started and Worker finished.
                logger.exception(
                    "Worker %s failed to receive a task",
                    worker_id,
                    extra={
                        "worker_id": worker_id,
                        "backend_alias": backend.alias,
                        "queue_name": queue_name,
                        **worker_log_fields(),
                    },
                )
                self.stderr.write(
                    self.style.ERROR("Failed to receive a task, see the logs")
                )
                if not continuous or shutdown.wait(interval):
                    break
                continue

            if not messages:
                if not continuous:
                    self.stdout.write("No tasks available, exiting")
                    break

                # Wait before polling again, unless the receive already waited.
                # The wait ends early when a shutdown is requested.
                if not wait_seconds and shutdown.wait(interval):
                    break
                continue

            for message in messages:
                # A task that cannot even be started must not take the worker
                # down with it: its message stays pending and is handed out
                # again.
                try:
                    result = self._run_broker_message(
                        backend, broker, message, worker_id
                    )
                except Exception:
                    logger.exception(
                        "Worker %s failed to process a task",
                        worker_id,
                        # The stream entry already names the task, its queue
                        # and its priority, so the record carries the full
                        # field set without a round trip to Redis.
                        extra=task_log_fields(
                            message.raw, worker_id, backend_alias=backend.alias
                        ),
                    )
                    self.stderr.write(
                        self.style.ERROR("Failed to process a task, see the logs")
                    )
                    # The task is not part of `tasks_processed`: the broker
                    # message is nacked and handed out again. Count it as a
                    # failure for the Worker finished record either way.
                    self._count_failure()
                    if not continuous or shutdown.wait(interval):
                        return tasks_processed
                    continue

                if result is None:
                    continue

                tasks_processed += 1
                if result.status != TaskResultStatus.SUCCESSFUL:
                    self._count_failure()
                if max_tasks > 0 and tasks_processed >= max_tasks:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Reached max tasks limit ({max_tasks}), stopping"
                        )
                    )
                    return tasks_processed

        return tasks_processed

    def _process_tasks_in_threads(
        self,
        executors,
        shutdown,
        backend,
        broker,
        queue_name,
        worker_id,
        continuous,
        interval,
        wait_seconds,
        max_tasks,
        claim_interval,
    ):
        """
        The worker loop of ``--threads``: receive here, run in the executors.

        This thread is still the only one reading the streams, as the
        process's one consumer, and the one sweeping for stale messages. It
        asks for no more messages than there are idle executors and hands
        each to one of them. The messages the executors hold are kept out of
        the next receive, since they are pending for this same consumer;
        they leave that set when the executor reports back, after it has
        acknowledged the message or left it pending.

        ``--max-tasks`` counts the tasks handed out, so no more than that
        many are ever started; a message whose task turns out not to need
        running gives its place back.
        """
        tasks_processed = 0
        #: Handle -> message, for the messages the executors hold.
        in_flight = {}
        failed_messages = 0
        #: A BaseException task code raised in an executor, to end the
        #: worker with once the other executors are done.
        stop_with = None
        exhausted = False
        # No sweep on the first pass: the interval has to elapse first.
        next_claim = monotonic() + claim_interval

        def collect(timeout=None):
            """Add up what the executors have finished since last time."""
            nonlocal tasks_processed, failed_messages, stop_with
            for outcome in executors.collect(timeout=timeout):
                if outcome is None:
                    # The pool's last resort caught what the job did not;
                    # _run_message_in_thread() makes that unreachable.
                    continue
                handle, result = outcome
                if isinstance(result, BaseException):
                    # Left in in_flight: the message must stay pending,
                    # neither served again nor acknowledged as RUNNING.
                    if stop_with is None:
                        stop_with = result
                    continue
                in_flight.pop(handle, None)
                if result == MESSAGE_FAILED:
                    failed_messages += 1
                elif result is not None:
                    tasks_processed += 1

        while not shutdown.is_set():
            collect()

            if stop_with is not None:
                break

            if failed_messages:
                # As inline: a run once stops at a message that could not be
                # run, and a continuous worker pauses before the message,
                # still pending, is served again.
                failed_messages = 0
                if not continuous or shutdown.wait(interval):
                    break

            if max_tasks > 0 and tasks_processed >= max_tasks:
                break

            if monotonic() >= next_claim:
                next_claim = monotonic() + claim_interval
                self._claim_stale_messages(broker, worker_id, exclude=in_flight.keys())

            limit = executors.idle_count()
            if max_tasks > 0:
                limit = min(limit, max_tasks - tasks_processed - len(in_flight))
            if limit <= 0:
                # Every executor is busy, or the tasks out make up the cap:
                # wait for one to come back rather than for the interval.
                collect(timeout=COLLECT_WAIT)
                continue

            # With tasks out, a blocking read is kept short, so that one
            # coming back frees its executor for the next message soon.
            wait = min(wait_seconds, COLLECT_WAIT) if in_flight else wait_seconds
            try:
                messages = broker.receive(
                    queue_name=queue_name,
                    max_messages=limit,
                    wait_seconds=wait,
                    worker_id=worker_id,
                    exclude=in_flight.keys(),
                )
            except Exception:
                logger.exception(
                    "Worker %s failed to receive a task",
                    worker_id,
                    extra={
                        "worker_id": worker_id,
                        "backend_alias": backend.alias,
                        "queue_name": queue_name,
                        **worker_log_fields(),
                    },
                )
                self.stderr.write(
                    self.style.ERROR("Failed to receive a task, see the logs")
                )
                if not continuous or shutdown.wait(interval):
                    break
                continue

            if not messages:
                if in_flight:
                    # The queue is empty for now, but the tasks out may
                    # still leave a message pending to run again; a run
                    # once only stops when they are all back.
                    if not wait:
                        # Not a timeout of 0, which would not wait at all
                        # and poll the streams in a tight loop.
                        collect(timeout=min(interval, COLLECT_WAIT) or COLLECT_WAIT)
                    continue
                if not continuous:
                    exhausted = True
                    break
                if not wait_seconds and shutdown.wait(interval):
                    break
                continue

            for message in messages:
                # receive() was capped by the idle executors, so one is free
                # for each message.
                index = executors.acquire()
                in_flight[message.handle] = message
                executors.submit(
                    index,
                    functools.partial(
                        self._run_message_in_thread,
                        backend,
                        broker,
                        message,
                        executors.worker_ids[index],
                    ),
                )

        while executors.busy:
            # The tasks already handed out finish first. A shutdown that runs
            # past --shutdown-timeout ends the process from the
            # GracefulShutdown timer, as it does for a task run inline.
            collect(timeout=COLLECT_WAIT)

        if stop_with is not None:
            # Out through the ExitStack, which keeps this consumer in the
            # group because it still holds the message.
            raise stop_with

        # Reported once the executors are done, so the output reads in order.
        if exhausted:
            self.stdout.write("No tasks available, exiting")
        elif max_tasks > 0 and tasks_processed >= max_tasks:
            self.stdout.write(
                self.style.WARNING(f"Reached max tasks limit ({max_tasks}), stopping")
            )

        return tasks_processed

    def _run_message_in_thread(self, backend, broker, message, worker_id):
        """
        Run one broker message in an executor thread.

        Returns:
            ``(handle, outcome)`` for the main thread's ``collect()``: the
            TaskResult, None when the task did not need running here, or
            :data:`MESSAGE_FAILED` when it could not be run at all, or the
            BaseException (SystemExit) that should end the worker.
        """
        try:
            result = self._run_broker_message(backend, broker, message, worker_id)
        except Exception:
            logger.exception(
                "Worker %s failed to process a task",
                worker_id,
                extra=task_log_fields(
                    message.raw, worker_id, backend_alias=backend.alias
                ),
            )
            self.stderr.write(
                self.style.ERROR("Failed to process a task, see the logs")
            )
            self._count_failure()
            return message.handle, MESSAGE_FAILED
        except BaseException as exc:
            # SystemExit raised by task code gets past run_task(), which
            # leaves the task RUNNING. Inline it ends the worker, and the
            # message, still pending, is reclaimed by another worker's sweep
            # and the task handed back as READY. The main thread does the
            # same once the other executors are done; serving the message
            # again here would only acknowledge it as RUNNING and lose it.
            logger.exception(
                "Worker %s is stopping: a task raised %s",
                worker_id,
                type(exc).__name__,
                extra=task_log_fields(
                    message.raw, worker_id, backend_alias=backend.alias
                ),
            )
            return message.handle, exc

        if result is not None and result.status != TaskResultStatus.SUCCESSFUL:
            self._count_failure()
        return message.handle, result

    def _count_failure(self):
        with self._failures_lock:
            self.tasks_failed += 1

    def _run_broker_message(self, backend, broker, message, worker_id):
        """
        Run the task a broker message names, then acknowledge the message.

        An exception from the run leaves the message with the broker: for a
        stream that means it stays pending for this consumer, to be served
        again or reclaimed by another worker.

        Returns:
            The TaskResult, or None if the task was claimed by someone else
            between the read and the run and so did not run here.
        """
        try:
            result = backend.run_task(message.task_id, worker_id=worker_id)
        except Exception:
            broker.nack(message)
            raise

        # Acknowledged either way: the task ran, or another caller has it and
        # redelivering the message would not help.
        broker.ack(message)

        if result is None:
            self.stdout.write(
                f"Task {message.task_id[:8]} is not ready to run; nothing to do"
            )
            return None

        status_style = (
            self.style.SUCCESS
            if result.status == TaskResultStatus.SUCCESSFUL
            else self.style.ERROR
        )
        self.stdout.write(
            f"Processed task {result.id[:8]}: {status_style(result.status)}"
        )
        return result

    def _remove_consumer(self, broker, worker_id):
        """Take this worker's consumer out of the group on the way out."""
        try:
            broker.remove_consumer(worker_id)
        except Exception:
            # Housekeeping only: the sweep removes it later either way.
            logger.exception("Worker %s failed to remove its consumer", worker_id)

    def _claim_stale_messages(self, broker, worker_id, exclude=None):
        """Take over the messages of workers that died, for this consumer."""
        try:
            claimed = broker.claim_stale_messages(worker_id, exclude=exclude)
        except Exception:
            logger.exception("Worker %s failed to claim stale tasks", worker_id)
            return

        if claimed > 0:
            self.stdout.write(f"Claimed {claimed} stale task(s)")

    def _report_signal(self, signum, count):
        """Report a received shutdown signal (called from the signal handler)."""
        name = signal_name(signum)
        if count == 1:
            message = (
                f"\nReceived {name}: no new tasks will be started. "
                "Waiting for the running task to finish "
                "(send the signal again to force exit)."
            )
        else:
            message = f"\nReceived {name} again: forcing immediate exit."
        self.stdout.write(self.style.WARNING(message))
        self.stdout.flush()
