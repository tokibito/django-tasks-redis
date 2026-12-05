# Changelog

## Unreleased

### Added

- **Python 3.15.** CI runs the suite on Python 3.15 with Django 6.1, the
  first Django release that supports it, and the package declares the
  Python 3.15 classifier.

## 0.5.0

### Added

- **`--threads M` on `run_redis_tasks`.** The worker runs M tasks at once
  in executor threads while staying one process with one consumer in the
  group: the main thread still reads the streams, sweeps for stale messages
  and handles the signals, and a read asks for no more messages than there
  are idle threads. The messages the threads are running are pending for
  that same consumer, so the reads leave them out without touching their
  idle time, and the worker's own stale-message sweep passes over them (the
  new `exclude=` argument of `RedisStreamsBroker.receive()` and
  `claim_stale_messages()`): `REDIS_CLAIM_TIMEOUT` means for them what it
  means for a worker running one task at a time. Each thread records its own id
  (`<worker id>-t1` to `-tM`) on the tasks it runs and calls
  `close_old_connections()` after every task. `--max-tasks` counts the
  tasks handed out, failures are counted across the threads, on `SIGTERM`
  the tasks in the threads finish before the worker exits, and a
  `SystemExit` from task code ends the worker once the other threads are
  done, as it does inline. The task code must be thread-safe, and the option
  only helps I/O-bound tasks; the README's *--threads M* and *Trade-offs*
  sections say what it saves and what it costs. The executor pool,
  `django_tasks_redis.threads`, is the one django-database-task ships as
  `django_database_task.threads`. The default is 1, with the loop
  unchanged, so existing projects need no changes.
  ([#44](https://github.com/tokibito/django-tasks-redis/issues/44))
- **`--workers N` on `run_redis_tasks`.** The command keeps N worker
  processes running from one invocation. Each worker is the command run
  again without `--workers`, so every other option reaches it unchanged and
  it is the single-process worker it has always been, with its own worker
  id and consumer in the group. With `--continuous` a worker that exits is
  replaced, after a growing delay for one that keeps failing right after
  starting, and one `Every worker is failing to start` WARNING when they
  all do at once. `SIGTERM`/`SIGINT` are forwarded to the workers and
  waited for within `--shutdown-timeout`, a second signal kills them,
  `SIGTTIN` and `SIGTTOU` add and remove a worker on POSIX, and the exit
  code is decided from what the workers reported, honouring
  `--empty-exit-code` and `--failed-exit-code`. `--max-tasks` with
  `--continuous` replaces a worker after that many tasks, the way
  gunicorn's `max_requests` does. Every record a worker writes carries
  `pid` and, under `--workers`, the `worker_index` of its slot, so it joins
  with the supervisor's records on `pid`. The supervisor,
  `django_tasks_redis.supervisor`, is the one django-database-task ships as
  `django_database_task.supervisor`. The README's new *Running several
  workers* section sets it beside systemd, Kubernetes and supervisord and
  spells out the trade-offs, among them that N workers are N stale-message
  sweeps per `--claim-interval`. The default is 1, the single process the
  command has always been, so existing projects need no changes.
  ([#44](https://github.com/tokibito/django-tasks-redis/issues/44))
- **`GET /tasks/status/` serves the queue statistics.** Without a task id,
  the status endpoint returns the dict of `get_queue_stats()` as JSON, the
  datetimes as ISO 8601 strings, scoped to one queue with `?queue_name=`. It
  is guarded by the same `status` authentication as
  `GET /tasks/status/<task_id>/`, and has the same shape as the `status/`
  endpoint of django-database-task.
- `get_pending_task_count()`, `get_queue_stats()` and `get_task_counts()` can
  be imported from `django_tasks_redis` itself, as they can from
  `django_database_task`.

### Changed

- **The pending count leaves out the delayed tasks that are not due.**
  `get_pending_task_count()` and the `pending_count` of `get_queue_stats()`
  count the READY tasks a worker would pick up now, the ones whose
  `run_after` is unset or has passed, as django-database-task does; a delayed
  task whose time has not come is counted in `delayed_count` only, so the two
  add up to the READY count of `get_task_counts()`. The
  `oldest_pending_waiting_since` and `newest_pending_waiting_since` bounds
  follow, so they no longer lie in the future. `delayed_count` is now read
  from the READY index as well, so a delayed task whose time has come but
  that no worker has moved to its stream yet counts as pending, not delayed.
  A dashboard or an alert on `pending_count` that relied on the delayed tasks
  being part of it adds `delayed_count` back.

### Fixed

- **A negative `days` on `POST /tasks/purge/` raised a 500.** The endpoint
  forwarded it to `purge_completed_tasks()`, whose `ValueError` escaped as an
  error page, where the management command and the executor already rejected
  it. The endpoint now answers `days must be a non-negative integer` with a
  400, as django-database-task does. Valid requests are unchanged.
  ([#60](https://github.com/tokibito/django-tasks-redis/issues/60))

## 0.4.0

**A deployment upgrading with stored results runs
`python manage.py rebuild_redis_status_index` once**, after every process is
on this version. Until then the task counts are read from every stored result,
as before, and a warning naming the command is logged once per process. A new
deployment needs nothing.

### Added

- **Simplified Chinese, Brazilian Portuguese and Spanish translations.** The
  admin, the task detail page and the help of the management commands are
  now translated under a `zh-hans`, `pt-br` or `es` locale, as they already
  were under a Japanese one.

- **A status index behind the task counts.** `get_status_counts()`,
  `get_task_counts()`, `get_pending_task_count()` and `get_queue_stats()`
  read one sorted set per status — for the backend and for each queue,
  holding the tasks in that status scored by the time they entered it —
  instead of every stored result, so a call costs the same with a hundred
  thousand results as with ten, and a metrics scrape every few seconds no
  longer keeps Redis busy with `SCAN`s. Every status write moves the task in
  the index within the same script or transaction as the hash write (the
  claim, the finish, the release by the stale sweep, the abandon, the reset,
  the delete), sweeping it out of the other statuses' sets, so the index
  follows the hashes under concurrent workers. An entry whose result has
  expired is dropped once it is older than the TTL of its status, on every
  read and whenever its set is written to. The READY set is scored by the
  time the task started waiting (`max(enqueued_at, run_after)`), so the
  queue age of `get_queue_stats()` comes from the set's two ends. The new
  `rebuild_redis_status_index` command and `executor.rebuild_status_index()`
  index the results a deployment stored before the index existed; each
  result is indexed by a script that reads its status again first, so
  workers can keep running throughout.
  ([#48](https://github.com/tokibito/django-tasks-redis/issues/48))
- **`purge_completed_tasks()` can filter by task path.** A new `task_path`
  argument limits the purge to the results of one task, so a deployment that
  keeps results for a long time in general can still clear a single noisy
  task's results early. The `purge_completed_redis_tasks` command takes the
  same filter as `--task-path`.
  ([#47](https://github.com/tokibito/django-tasks-redis/issues/47))
- **Queue age in `get_queue_stats()`.** The dict now carries
  `oldest_pending_waiting_since` and `newest_pending_waiting_since`, the time
  the oldest and newest READY task started waiting (`None` when there is
  none): for a delayed task the clock starts at its `run_after`, the moment
  it becomes due, not at `enqueued_at`, so a task that is not due yet does
  not read as queue age. The backend gained the matching `get_queue_stats()`
  and `executor.get_queue_stats()` returns its result; the counts and the
  waiting times come out of the same read of the status index above (or of
  one scan of the results, until the index is built). The README's new
  *Monitoring* section points at the queue stats for queue state and at the
  `task_finished` signal for task duration.
  ([#46](https://github.com/tokibito/django-tasks-redis/issues/46))
- **Task list filters in the admin.** The task list's sidebar now filters by
  status, queue, task path and priority. The filter choices come from one
  pass over the stored tasks, shared by all four filters, and the filtering
  itself happens in the pass the listing already makes.
  ([#45](https://github.com/tokibito/django-tasks-redis/issues/45))

### Fixed

- **`--help` on the management commands raised `TypeError`.**
  `run_redis_tasks --help`, `purge_completed_redis_tasks --help` and
  `rebuild_redis_status_index --help` ended in `TypeError: expected string or
  bytes-like object, got '__proxy__'` instead of printing the usage text: the
  command description was a lazy translation, which argparse cannot format as
  the parser description — nor, on Python 3.14, as an option's help. The
  description and the option help are now translated when the parser is
  built, so they are still shown in Japanese under a Japanese locale. The
  commands themselves were not affected.
  ([#54](https://github.com/tokibito/django-tasks-redis/issues/54))

- **Part of the admin and of the command help was shown in English under a
  Japanese locale.** The Japanese catalogue had no entry for 34 strings
  added since it was last updated: the admin's list filters, columns and
  delete action, the task detail page, `purge_completed_redis_tasks
  --task-path` and the shutdown and exit-code options of `run_redis_tasks`.
  They are now translated. The "task was not found" message of the detail
  page is now one sentence around the task ID instead of two pieces, so it
  can be translated in the word order of the language, and its "Back to Task
  List" link is now translated too.
  ([#56](https://github.com/tokibito/django-tasks-redis/issues/56))

- **`test_wait_blocks_until_timeout` could fail on Windows.** Windows can
  measure a `threading.Event.wait()` slightly short of its timeout, so the
  test's `elapsed >= 0.1` failed intermittently there, CI included. The
  lower bound is now 0.08, still below one Windows clock tick and still
  failing on an instant return; what the test checks is that `wait()`
  blocked, not the exact duration.
  ([#51](https://github.com/tokibito/django-tasks-redis/pull/51))

## 0.3.0

**`get_auth_handler()` is gone.** A project that overrides the singular hook
has to move to `get_auth_handlers()` or every call answers `403`; the `403`
body names the method to override.

### Added

- **Windows Server.** `GracefulShutdown` handles `SIGBREAK` on Windows in
  addition to `SIGINT` and `SIGTERM`, so a worker stopped with Ctrl-Break, or
  by a service manager sending `CTRL_BREAK_EVENT` to its process group,
  finishes the running task before exiting; Ctrl-C, which NSSM and WinSW
  send on stop, was already handled, and nothing on Windows delivers
  `SIGTERM`. The README's *Graceful Shutdown* section now says which ways of
  stopping a process on Windows reach the handler and which are a hard kill,
  *Deployment examples* gained NSSM and WinSW services with the stop timeout
  set longer than `--shutdown-timeout`, and *Running from a job scheduler*
  gained a Task Scheduler shape whose *Do not start a new instance* setting
  takes the place of `flock`. A new test starts a worker as a child process
  and stops it the way a supervisor would, on every platform.
  ([#41](https://github.com/tokibito/django-tasks-redis/issues/41))
- **`--empty-exit-code` and `--failed-exit-code` for `run_redis_tasks`.**
  Both default to 0, so an existing cron line or Kubernetes `Job` sees no
  change. `--empty-exit-code CODE` exits with `CODE` when no task was
  processed, `--failed-exit-code CODE` exits with `CODE` when at least
  one task failed or could not be run, and takes precedence over the
  empty code. Both are validated to 0–255, the range the operating
  system actually reports; anything larger is rejected before the
  command starts. What counts as a failure is a task that ended FAILED
  or one the worker could not run at all; a Redis error during a
  fetch is an infrastructure fault, logged at `ERROR` but not counted.
  The `Worker finished` log record carries the same exit code, so a
  scheduler and a JSON operator agree on what happened. A new
  *Running from a job scheduler* section in the README carries over
  the exit-code table, the `flock` to keep a slow run from being
  overlapped, and the two systemd unit shapes from django-database-task,
  with the command name changed to `run_redis_tasks`.
  ([#24](https://github.com/tokibito/django-tasks-redis/issues/24))
- **Structured logging.** Task and worker records carry their context as
  attributes instead of only being baked into the message, so a JSON
  formatter emits fields an operator can filter on rather than one opaque
  string. Every task record carries `task_id`, `task_path`, `queue_name`,
  `priority`, `backend_alias` and `worker_id`; completed runs add `status`
  (`SUCCESSFUL` or `FAILED`) and `duration_ms`, measured with
  `time.monotonic()` around the call so it stays accurate when a recovery
  sweep rewrites the stored timestamps; failures add `error_class`. A new
  `Task started` record fires before the function call, and the
  `Task abandoned` record written by `mark_task_failed()` carries the same
  fields. `run_redis_tasks` emits `Worker started` and `Worker finished`
  records, the latter with `tasks_processed`, `tasks_failed` and
  `exit_code`; the records it writes when the read from the broker raised,
  or when it could not run the task a message named, carry the same fields
  as the records around them. A new *Structured logging* section in the
  README lists every record with its level, and carries over the
  dependency-free `JSONFormatter` example and the `LOGGING` configuration
  from django-database-task, with the logger name changed to
  `django_tasks_redis`. `duration_ms` is also the single value a
  metrics integration reads for its duration histogram, so the backend
  is the one place that measures it.
  ([#23](https://github.com/tokibito/django-tasks-redis/issues/23))
- **`get_auth_handlers(endpoint=None)` and the `AUTH_HANDLERS` /
  `AUTH_HANDLER_OPTIONS` backend options.** A backend returns a list of
  handlers from `get_auth_handlers()`; the views accept a request as soon as
  one handler accepts it, so the service that calls the endpoints and an
  external cron job can use different credentials on the same backend. When
  every handler rejects, the first rejection is returned. An entry in
  `AUTH_HANDLERS` can be a dotted path, a callable, an instance, or a dict
  with `HANDLER`, `OPTIONS` and `ENDPOINTS`; the last limits a handler to a
  subset of `run`, `run_one`, `status`, `execute` and `purge`. The
  configuration is loaded once per backend instance from a `cached_property`.
- **Bundled authentication handlers** in `django_tasks_redis.auth`:
  `SharedSecretAuth` (a token in a header, compared with `hmac.compare_digest`),
  `HMACAuth` (a signature over timestamp, method, path and body, with replay
  protection) and `StaffOnlyAuth`, plus `build_signature()` for callers.
  Secrets are read from a setting or an environment variable by name rather
  than written into `OPTIONS`. `BaseAuthHandler`, `HMACAuth`,
  `SharedSecretAuth`, `StaffOnlyAuth`, `build_signature` and `AUTH_ENDPOINTS`
  are importable from `django_tasks_redis.auth`.
  ([#25](https://github.com/tokibito/django-tasks-redis/issues/25))
- **`backend.broker`, a `RedisStreamsBroker`** with the consuming interface
  django-database-task gives its pull brokers: `receive()` returns
  `BrokerMessage` objects, `ack()` sends `XACK` and `XDEL`, `nack()` leaves
  the entry pending, and `claim_stale_messages()` takes over what a dead
  consumer left. Reading, acknowledging, promoting delayed tasks and the
  stale-message sweep moved out of the `executor` functions into it; those
  functions still work as they did, as wrappers over the broker. A backend
  subclass can name another class with `broker_class`.
  ([#26](https://github.com/tokibito/django-tasks-redis/issues/26))
- **Graceful shutdown for `run_redis_tasks`**, the one django-database-task
  has. On `SIGTERM` or `SIGINT` the worker starts no new task, finishes the
  one it is running, writes its result and exits 0; a second signal forces
  an immediate exit, and `--shutdown-timeout` bounds the wait so the process
  exits on its own terms rather than being `SIGKILL`ed by the platform.
  `--no-graceful-shutdown` leaves the signal handlers alone. Before, the
  handler only set a flag: a second signal did nothing, and nothing was
  reported when the first arrived. The worker's blocking read on the streams
  is now taken in one second steps, so a shutdown is noticed within about a
  second instead of `REDIS_BLOCK_TIMEOUT`. `GracefulShutdown`,
  `is_shutdown_requested()` and `get_active_shutdown()` are importable from
  `django_tasks_redis` for a worker loop or a task function of your own, and
  `executor.process_tasks()` takes a `stop_event`.
  ([#22](https://github.com/tokibito/django-tasks-redis/issues/22))

### Changed

- **The test suite runs on Windows.** The tests that deliver a `SIGTERM` or
  `SIGINT` to the test process with `os.kill()` are skipped there, because
  on Windows `os.kill()` terminates the process instead of running the
  handler, and a whole-suite run used to look like a hang; the tests that
  only install the handlers now sit in their own classes and run everywhere.
  CI gained a Windows job against a native Redis build.
  ([#36](https://github.com/tokibito/django-tasks-redis/issues/36))
- The HTTP task endpoints run every handler a backend returns from
  `get_auth_handlers()`, not just one. The empty-list-stays-closed behavior
  from 0.2.0 is kept: a backend that returns no handlers still answers `403`
  on every endpoint.
- `RedisTaskBackend.run_task()` takes `from_statuses` and returns `None`
  instead of a `TaskResult` when the task is not in one of them. A caller
  that used it directly on a task it had already moved to RUNNING now gets
  `None`; let `run_task()` do the claim instead.
- `run_redis_tasks` receives from the broker and acknowledges each message
  after the task ran, the way `run_database_tasks` does against a pull
  broker. Its options and output are unchanged.
- `executor.fetch_task()` still returns the task hash with the message handle
  under `_stream_key` and `_message_id`, but the handle is no longer how the
  worker acknowledges a message. Use `backend.broker.receive()` and `ack()`
  for a loop of your own.
- `RedisTaskBackend._ensure_consumer_group()`, a private method, is gone;
  `backend.broker.ensure_consumer_group(stream_key)` replaces it.

### Fixed

- **A worker and an external trigger could both run the same task.** The
  worker path checked that a task was READY when it read the message, and
  `run_task()` later wrote RUNNING with a plain `HSET`; a request to
  `execute/<id>/` (or any `run_task_by_id()` caller) landing in between
  claimed the task too, and both executed it. `run_task()` now claims the
  task itself, through a new `claim_task()` script that checks the status
  and records the attempt together, and returns `None` when the claim is
  lost. The worker acknowledges such a message like any other for a task
  that is no longer READY and moves on to the next one; `run_task_by_id()`
  uses the same claim instead of one of its own.
  ([#18](https://github.com/tokibito/django-tasks-redis/issues/18))
- **Dead consumers are removed from the consumer group.** Every
  `run_redis_tasks` start added a consumer named after its worker id, and
  nothing ever ran `XGROUP DELCONSUMER`, so the group grew by one entry per
  worker start and `XINFO CONSUMERS` got less useful over time. A worker now
  removes its own consumer when it exits, and the stale-message sweep removes
  any consumer that has been idle for `REDIS_CLAIM_TIMEOUT` and holds no
  pending message, the sweeping worker's own excepted. A consumer that still
  holds messages is kept until the sweep has reclaimed them, since deleting it
  would lose them.
  ([#19](https://github.com/tokibito/django-tasks-redis/issues/19))

## 0.2.1

### Fixed

- **An idle continuous worker raised `TimeoutError` every
  `REDIS_BLOCK_TIMEOUT` on redis-py 8.** `REDIS_SOCKET_TIMEOUT` was left out
  of the connection arguments when unset so that redis-py would apply its own
  default, which was no timeout up to redis-py 7. redis-py 8 defaults it to 5
  seconds, the length of the default `XREADGROUP` block, so the socket gave
  up the moment the block would have returned and `run_redis_tasks
  --continuous` logged a traceback and `Failed to process a task` on every
  idle wait. Tasks still ran. The socket timeout is now passed as `None`
  unless configured, and a configured value at or below `REDIS_BLOCK_TIMEOUT`
  is reported with a warning when the backend starts.
  ([#27](https://github.com/tokibito/django-tasks-redis/issues/27),
  [#29](https://github.com/tokibito/django-tasks-redis/pull/29))

## 0.2.0

**The HTTP task endpoints are closed by default.** A project that uses them
has to override `get_auth_handler()` before upgrading, or every call answers
`403`. Nothing else needs a change, apart from one `migrate` run for the admin
permissions.

**Tasks are now delivered at least once.** A worker that dies leaves its
message pending; another worker reclaims it after `REDIS_CLAIM_TIMEOUT` and
runs the task again, which before this release never happened. Two things
follow: `REDIS_CLAIM_TIMEOUT` (default 300 seconds) must be longer than the
longest task the workers run, or a task still running is executed a second
time, and task functions should be idempotent, since a worker can die
between finishing the work and recording the result.

### Added

- **`REDIS_SOCKET_CONNECT_TIMEOUT`**, **`REDIS_HEALTH_CHECK_INTERVAL`**,
  **`REDIS_SOCKET_TIMEOUT`** and **`REDIS_SOCKET_KEEPALIVE`**, passed
  through to redis-py from both a `REDIS_URL` and individual parameters.
  Without them a Redis restart or a network partition left a worker blocked
  on a half-open socket for as long as the kernel allowed. The connect
  timeout defaults to 5 seconds and the health check interval to 30; set an
  option to `None` to drop its default. `REDIS_SOCKET_TIMEOUT` has no default
  because it also bounds the worker's blocking read, so a value below
  `REDIS_BLOCK_TIMEOUT` makes every fetch raise.
  ([#11](https://github.com/tokibito/django-tasks-redis/pull/11))
- **`REDIS_MAX_DELIVERIES`** (default 5). A task that has been started this
  many times without finishing is given up on the next time its message is
  reclaimed: it is marked FAILED with a `TaskAbandoned` error and shows up in
  the admin instead of being retried forever. Only starts count, not
  deliveries, and a task that already finished keeps its result. `0`
  disables the cap.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9),
  [#16](https://github.com/tokibito/django-tasks-redis/pull/16))
- **`REDIS_SCAN_BATCH_SIZE`** (default 500), the number of tasks read per
  round trip when the admin, the statistics and the purge walk the results
  index. `purge_completed_redis_tasks --batch-size` was accepted and ignored
  before; it now overrides this for one run, and applies the setting when it
  is not given.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9),
  [#20](https://github.com/tokibito/django-tasks-redis/pull/20))
- **`REDIS_SSL_CA_CERTS`**, the path of a CA certificate to verify the
  server with, for a Redis or Valkey behind TLS with a self-signed or private
  CA. It takes effect with `REDIS_SSL=True` or a `rediss://` URL; set without
  either, it is ignored with a warning in the log rather than silently.
  ([#1](https://github.com/tokibito/django-tasks-redis/pull/1))
- **Admin permissions that can be granted.** `RedisTask` moved from
  `admin.py` to `models.py`, so Django now creates its `ContentType` and
  `Permission` rows. Previously no such rows existed and the admin was, in
  practice, superuser-only. The permissions reflect what the admin can do:
  `view_redistask` for the list and detail pages, `delete_redistask` for
  deleting, and a new `run_redistask` for running and retrying. There is no
  table to add to or edit, so no `add` or `change` permission exists.
  Existing installations need one `migrate` run for the rows to appear.
- Searching the admin task list by id. The search box was rendered before but
  did nothing. ([#7](https://github.com/tokibito/django-tasks-redis/pull/7))

### Changed

- **A continuous worker waits on the streams** for up to
  `REDIS_BLOCK_TIMEOUT` instead of sleeping between polls. The setting was
  parsed and never used. `--interval` now only applies when the wait is
  disabled with `REDIS_BLOCK_TIMEOUT: 0`; the block timeout also bounds how
  long a shutdown signal takes to be noticed.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- **Acknowledged stream entries are deleted.** The worker only ever sent
  `XACK`, so each priority stream grew by one entry per task forever.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- **`purge_completed_tasks()` and `purge_completed_redis_tasks` refuse a
  negative `days`.** A negative age put the cutoff in the future, matched
  every completed task and deleted the whole history. `--dry-run` no longer
  writes anything, not even index housekeeping.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- **A connection error is no longer mistaken for an empty queue.** The
  fetch and the stale-message sweep caught every exception where they meant
  to tolerate a stream that did not exist yet, so a Redis that had gone away
  or refused authentication looked like a worker with nothing to do. Only
  `NOGROUP` is tolerated now.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- **The HTTP task endpoints answer `403` until authenticated.**
  `get_auth_handler()` was documented as the authentication hook, but nothing
  called it, so `/tasks/run/`, `/tasks/execute/<id>/`, `/tasks/status/<id>/`
  and `/tasks/purge/` accepted every request: anyone who could reach them
  could run every queued task, read a task's arguments, return value and
  tracebacks, or delete the task history. The hook now runs before each
  view, and a backend whose `get_auth_handler()` returns `None` (the default)
  keeps its endpoints closed. Override it to open them; the README shows a
  shared-secret handler. A request naming an unknown backend gets `400`
  instead of raising, and a non-numeric `max_tasks` or `days` gets `400`
  instead of a 500.
  ([#8](https://github.com/tokibito/django-tasks-redis/pull/8))
- The admin actions declare the permissions they need: running and
  retrying want `run_redistask`, deleting wants `delete_redistask`. Before,
  all three were offered to anyone who could open the changelist, and
  `has_delete_permission()` returned `True` without looking at the user.
  ([#7](https://github.com/tokibito/django-tasks-redis/pull/7))
- The admin task detail page checks `view_redistask`. It was reachable by
  any staff account by URL, with the task's arguments, result and
  tracebacks. ([#7](https://github.com/tokibito/django-tasks-redis/pull/7))
- The admin detail page follows the admin's dark mode. Its colours were
  hard-coded for the light theme and now come from Django's admin CSS
  variables. ([#12](https://github.com/tokibito/django-tasks-redis/pull/12))

### Fixed

- **A delayed task could be queued more than once.** Promotion from the
  delayed set ran `ZRANGEBYSCORE`, `HGETALL`, `XADD`, `ZREM` with nothing
  serialising it, on every worker on every fetch, so two idle workers
  reading the same due task both queued it, and a task that re-enqueues
  itself with `run_after` fanned out exponentially. Promotion is one atomic
  script in which `ZREM` is the claim.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- **A task whose worker died was never run again.** Stale messages were
  reclaimed for a random consumer id nobody read from, and the fetch only
  ever asked for new messages, so a reclaimed message bounced between
  phantom consumers forever. Messages are reclaimed for the sweeping
  worker's own consumer, which serves its own pending messages before new
  ones, and a task the dead worker left RUNNING is handed back as READY when
  its message is reclaimed.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- Recovery looked at only the first 100 pending entries of each stream.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- A task fetched before its `run_after` was acknowledged and dropped. It
  goes back to the delayed set.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- A task delayed further out than `REDIS_RESULT_TTL` lost its data before it
  was due. The result now outlives the delay.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- `run_task_by_id()` read the status and then wrote it, so an external
  trigger delivered twice ran the task twice. The claim is atomic, and a
  retry of a FAILED task keeps its error history instead of erasing it.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- A `task_path` that can no longer be imported left the task RUNNING with
  no error and took a `--continuous` worker down. It is recorded as FAILED
  and the worker carries on.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- `deserialize_datetime()` returned whatever the stored string carried, so a
  value written under a different `USE_TZ` raised `TypeError: can't compare
  offset-naive and offset-aware datetimes` inside the worker. Naive and
  aware values are normalised to the reader's setting, preserving the
  instant. ([#11](https://github.com/tokibito/django-tasks-redis/pull/11))
- Enqueue writes the task hash, the index entry and the queue entry in one
  transaction, so a task can no longer be stored but never queued.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- The admin task list, the statistics and the purge walked the results index
  with one round trip per task. They use `SSCAN` and pipelined `HGETALL`.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9))
- **The admin templates and translations are in the package.** Neither the
  wheel nor the sdist contained `templates/` or `locale/`, so on any install
  that was not a source checkout, clicking a task in the admin raised
  `TemplateDoesNotExist`. The release build now compiles the translation
  catalogue too, since gettext reads `.mo` at runtime and only `.po` is in
  the repository. ([#6](https://github.com/tokibito/django-tasks-redis/pull/6))
- Admin pagination was off by one page: the page number was read as
  0-indexed while Django generates 1-indexed links, so each page showed the
  next page's rows and the last page was empty. `?p=abc` returned a 500 and
  now falls back to the first page.
  ([#7](https://github.com/tokibito/django-tasks-redis/pull/7))
- Django's built-in `delete_selected` action is no longer offered in the
  admin. It deleted from a queryset that is always empty, so it reported
  success while removing nothing. *Delete selected tasks* is the action that
  removes tasks from Redis.
  ([#7](https://github.com/tokibito/django-tasks-redis/pull/7))
- `get_actions()` accepts the `action_location` argument Django 6.1 passes,
  so a changelist request no longer emits a `RemovedInDjango70Warning`, and
  actions on the change form keep working. Django 6.0 is unaffected.
  ([#10](https://github.com/tokibito/django-tasks-redis/pull/10))
- Building from source needs setuptools 77 or newer, which is what the
  license metadata in `pyproject.toml` already required; the declared floor
  was too low to build the project at all.

### Documentation

- `REDIS_RESULT_TTL` is documented with its real default of 30 days, not 7,
  and `REDIS_COMPLETED_TASK_TTL`, which existed but was not listed, is
  documented. ([#6](https://github.com/tokibito/django-tasks-redis/pull/6))
- `run_redis_tasks --workers` is gone from the README. The command never
  defined it. Run more processes to scale.
  ([#6](https://github.com/tokibito/django-tasks-redis/pull/6))
- A *Permissions* table for the admin, and a section on opening the HTTP
  endpoints. ([#8](https://github.com/tokibito/django-tasks-redis/pull/8))
- A *Delivery guarantees* section on what at-least-once means for
  `REDIS_CLAIM_TIMEOUT` and task design, and a *Connection robustness*
  section on the new connection options, including that redis-py's default
  retry policy multiplies the connect timeout.
  ([#9](https://github.com/tokibito/django-tasks-redis/pull/9),
  [#11](https://github.com/tokibito/django-tasks-redis/pull/11),
  [#16](https://github.com/tokibito/django-tasks-redis/pull/16))
- `CONTRIBUTING.md`, covering the development setup, running the tests
  against Redis and Valkey, and what a pull request needs. The test suite
  reads `REDIS_URL` from the environment to run against another server.
  ([#15](https://github.com/tokibito/django-tasks-redis/pull/15))
- This file. ([#15](https://github.com/tokibito/django-tasks-redis/pull/15))

## 0.1.0

Initial release: a task backend for Django 6.0's task framework on Redis
Streams, with `run_redis_tasks` and `purge_completed_redis_tasks`, a Django
admin for the tasks, HTTP endpoints for external schedulers, and TLS through
`REDIS_SSL` or a `rediss://` URL.
