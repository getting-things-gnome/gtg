# -----------------------------------------------------------------------------
# Getting Things GNOME! - a personal organizer for the GNOME desktop
# Copyright (c) 2008-2013 - Lionel Dricot & Bertrand Rousseau
# Copyright (c) 2020 - Mildred Ki'Lya
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more
# details.
#
# You should have received a copy of the GNU General Public License along with
# this program.  If not, see <http://www.gnu.org/licenses/>.
# -----------------------------------------------------------------------------

"""
Backend for storing/loading tasks in CalDAV Tasks
"""
import logging
import re
import threading
import time
from collections import defaultdict
from uuid import NAMESPACE_URL, UUID, uuid5
from datetime import date, datetime
from gettext import gettext as _
from hashlib import md5

import caldav
import requests
from dateutil.tz import UTC
from gi.repository import GLib
from GTG.backends.backend_signals import BackendSignals
from GTG.backends.generic_backend import GenericBackend
from GTG.backends.periodic_import_backend import PeriodicImportBackend
from GTG.core.dates import LOCAL_TIMEZONE, Accuracy, Date
from GTG.core.interruptible import Interrupted, interruptible
from GTG.core.networkmanager import is_connection_up
from GTG.core.tasks import Task, Status as TaskStatus
from vobject import iCalendar

logger = logging.getLogger(__name__)
# found elsewhere, should be factorized
TAG_REGEX = re.compile(r'\B@\w+[-_()\w]*')
MAX_CALENDAR_DEPTH = 500

# How long a backend worker thread may wait for the GTK main loop to run
# one of its apply callbacks (see Backend._run_in_main) before giving up
# on the current cycle. The main loop normally gets to idle callbacks
# within milliseconds; hitting this timeout means it is stalled or gone
# (typically during shutdown).
MAIN_LOOP_APPLY_TIMEOUT = 30  # seconds


class MainLoopStalled(Exception):
    """The GTK main loop did not run an apply callback in time.

    Raised by Backend._run_in_main when MAIN_LOOP_APPLY_TIMEOUT expires.
    Callers abandon the current operation; for the periodic import the
    next tick retries from scratch."""
DAV_TAG_PREFIX = 'DAV_'
REMOTE_UID_ATTR = 'remote_uid'

# Set of fields whose change alone won't trigger a sync up
DAV_IGNORE = {'last-modified',  # often updated alone by GTG
              'sequence',  # internal DAV value, only set by translator
              'percent-complete',  # calculated on subtask and status
              'completed',  # GTG date is constrained
              'uid',  # identity, not a change: for non-UUID server
                      # UIDs the task id is a uuid5 mapping and the two
                      # sides legitimately never match (see
                      # uid_to_task_id); treating that as a diff made
                      # every set_task rewrite the todo and inflate its
                      # SEQUENCE forever
              }


# CalDAV UIDs are opaque unique strings (RFC 5545), while GTG task ids
# are UUIDs. Valid UUID strings are used as-is; anything else is mapped
# to a stable name-based UUID (RFC 4122, uuid5) so that the same remote
# UID always yields the same task id across sync runs.
UUID_NAMESPACE = uuid5(NAMESPACE_URL, 'gtg://backend_caldav')


def uid_to_task_id(uid) -> UUID:
    """Map a CalDAV UID (any unique string) to a stable GTG task UUID."""
    if isinstance(uid, UUID):
        return uid
    try:
        return UUID(uid)
    except (TypeError, AttributeError, ValueError):
        return uuid5(UUID_NAMESPACE, str(uid))


def remote_uid(task: Task, namespace: str) -> str:
    """The UID the server knows this task by.

    uid_to_task_id() is deliberately one-way (uuid5), so a task
    imported from a server whose UIDs are not UUIDs cannot yield its
    remote UID back from its id. Sending the GTG id in RELATED-TO
    would point the server at a UID it never issued, and the
    relationship would be silently dropped. The original UID is kept
    as a task attribute at import time; tasks created in GTG are
    pushed with their own id as UID, so falling back on it is correct.
    """
    return (task.get_attribute(REMOTE_UID_ATTR, namespace=namespace)
            or str(task.id))


def _dav_failure_errno(error):
    """Map a raised exception to the BackendSignals error code that best
    describes it, or None when it is not a known CalDAV failure and must
    propagate untouched.

    AuthorizationError is checked first on purpose: it is a subclass of
    DAVError. Anything that is a transport problem (a requests error such
    as a refused connection or DNS failure, or any other DAV protocol
    error) is reported as a network failure, which the GUI shows as a
    transient warning and the periodic timer will retry on its own.
    """
    if isinstance(error, caldav.lib.error.AuthorizationError):
        return BackendSignals.ERRNO_AUTHENTICATION
    if isinstance(error, (caldav.lib.error.DAVError,
                          requests.exceptions.RequestException)):
        return BackendSignals.ERRNO_NETWORK
    return None


class Backend(PeriodicImportBackend):
    """
    CalDAV backend
    """

    _general_description = {
        GenericBackend.BACKEND_NAME: 'backend_caldav',
        GenericBackend.BACKEND_ICON: 'applications-internet',
        GenericBackend.BACKEND_HUMAN_NAME: _('CalDAV tasks'),
        GenericBackend.BACKEND_AUTHORS: ['Mildred Ki\'Lya',
                                         'François Schmidts'],
        GenericBackend.BACKEND_TYPE: GenericBackend.TYPE_READWRITE,
        GenericBackend.BACKEND_DESCRIPTION:
        _('Lets you synchronize your GTG tasks with CalDAV tasks'),
    }

    _static_parameters = {
        "period": {
            GenericBackend.PARAM_TYPE: GenericBackend.TYPE_INT,
            GenericBackend.PARAM_DEFAULT_VALUE: 15},
        "username": {
            GenericBackend.PARAM_TYPE: GenericBackend.TYPE_STRING,
            GenericBackend.PARAM_DEFAULT_VALUE: ''},
        "password": {
            GenericBackend.PARAM_TYPE: GenericBackend.TYPE_PASSWORD,
            GenericBackend.PARAM_DEFAULT_VALUE: ''},
        "service-url": {
            GenericBackend.PARAM_TYPE: GenericBackend.TYPE_STRING,
            GenericBackend.PARAM_DEFAULT_VALUE: ''},
        "is-first-run": {
            GenericBackend.PARAM_TYPE: GenericBackend.TYPE_BOOL,
            GenericBackend.PARAM_DEFAULT_VALUE: True},
        "default-calendar": {
            GenericBackend.PARAM_TYPE: GenericBackend.TYPE_STRING,
            GenericBackend.PARAM_DEFAULT_VALUE: 'gtg'},
    }

    #
    # Backend standard methods
    #

    def __init__(self, parameters):
        """
        See GenericBackend for an explanation of this function.
        Re-loads the saved state of the synchronization
        """
        super().__init__(parameters)
        self._dav_client = None
        self._cache = TodoCache()
        # ids (str) of the tasks the import removed locally because
        # their todo is gone from the server: the datastore echoes those
        # removals back as local deletions to push, remove_task must
        # skip them.
        self._import_removed = set()

    def initialize(self) -> None:
        super().initialize()
        self._dav_client = caldav.DAVClient(
            url=self._parameters['service-url'],
            username=self._parameters['username'],
            password=self._parameters['password'])

    @interruptible
    def do_periodic_import(self) -> None:
        # Don't even try while the OS reports no connectivity: it would
        # only produce a cascade of connection tracebacks (#1324). The
        # periodic timer will call us again once the machine is back
        # online.
        if not is_connection_up():
            logger.debug("No network connectivity, skipping CalDAV import "
                         "for %r", self.get_id())
            return
        try:
            # No datastore.mutex here: the worker must never hold it
            # while _run_in_main waits on the main loop (lock ordering,
            # see the threading model note on _run_in_main). The apply
            # callbacks take it themselves, on the main thread.
            self._do_periodic_import()
        except MainLoopStalled:
            logger.error(
                "Main loop did not process the CalDAV import for %r in "
                "time; abandoning this cycle, the next periodic tick "
                "will retry", self.get_id())
            return
        except Exception as error:
            errno = _dav_failure_errno(error)
            if errno is None:
                # Not a known auth/network failure: let it surface.
                raise
            # Report it to the GUI (a clear banner) instead of killing the
            # sync thread; the next periodic cycle will retry (#1322, #1324).
            logger.warning("CalDAV sync failed for %r, reporting %s: %s",
                           self.get_id(), errno, error)
            BackendSignals().backend_failed(self.get_id(), errno)

    @interruptible
    def set_task(self, task: Task) -> None:
        if self._parameters["is-first-run"] or not self._cache.initialized:
            logger.warning("not loaded yet, ignoring set_task")
            return
        # Adding a task to the datastore mutates GTK-facing list models,
        # which is only legal on the main thread (#1359).
        try:
            self._run_in_main(self._add_task_if_missing, task)
        except MainLoopStalled:
            # Only plausible while the main loop is going away; skip the
            # local publication, the remote push below is still safe.
            logger.error("Main loop unavailable, task %r not published "
                         "to the datastore", task.id)
        # read before the push rewrites the todo's RELATED-TO
        parent_ids = self._parent_ids(task)
        self._set_task(task)
        self._push_parents(parent_ids)

    @interruptible
    def remove_task(self, tid) -> None:
        """Push a local deletion to the server. The task is already
        gone from the local store (that removal is what triggered the
        'removed' signal), so this must only delete the remote todo."""
        if tid is not None and str(tid) in self._import_removed:
            # removed by the import, not by the user: the todo is
            # already gone from this calendar, and the cache may now
            # hold a live todo for that id (moved to another calendar)
            self._import_removed.discard(str(tid))
            return
        if self._parameters["is-first-run"] or not self._cache.initialized:
            logger.warning("not loaded yet, ignoring remove_task")
            return
        if not tid:
            logger.warning("no task id passed to remove_task call, ignoring")
            return
        # tid may arrive as a UUID object (task.id) from the queue;
        # the todo cache is keyed by str(task.id), so normalize.
        self._remove_task(str(tid))

    #
    # real main methods
    #

    def _run_in_main(self, func, *args):
        """Run func(*args) on the GTK main thread and wait for the result.

        Threading model of this backend (#1359): worker threads (the
        periodic import timer and the setting thread) do all the network
        I/O, but every mutation of the datastore or of Task GObject
        properties must happen on the main thread. Mutating them from a
        worker fires GObject notifications there, the GTK sorters and
        filters react on the wrong thread, and gtk_tim_sort asserts.
        This method is the single bridge: workers hand the mutating
        callback over to the main loop and block until it has run, then
        get its return value; an exception raised by func is re-raised
        here, in the worker, so the caller's error handling applies.

        Lock ordering rule: never call this while holding
        datastore.mutex. The callback may take the mutex itself (it runs
        on the main thread, where nothing blocks on it for long); a
        worker holding it while waiting here could deadlock with any
        main-thread code trying to acquire it.

        If this thread *is* the main thread (unit tests, or a future
        main-thread caller), func runs directly: there is no other
        thread to marshal to, and waiting on the loop from within the
        loop would deadlock.

        The wait is chunked so that:
        - quit requests interrupt it promptly (cancellation_point raises
          Interrupted, unwound by @interruptible upstream);
        - a stalled or stopped main loop raises MainLoopStalled after
          MAIN_LOOP_APPLY_TIMEOUT instead of hanging the worker forever.
        In both bail-out cases a flag turns the still-pending callback
        into a no-op if the main loop ever gets around to it: better to
        drop an apply than to mutate the datastore mid-shutdown. The
        flag cannot stop a callback that has already started, only one
        that has not run yet.
        """
        if threading.current_thread() is threading.main_thread():
            return func(*args)
        state = {'value': None, 'error': None, 'abandoned': False}
        done = threading.Event()

        def _apply():
            if state['abandoned']:
                return False  # the worker gave up; touch nothing
            try:
                state['value'] = func(*args)
            except Exception as error:  # re-raised in the worker below
                state['error'] = error
            finally:
                done.set()
            return False  # one-shot idle callback

        GLib.idle_add(_apply)
        deadline = time.monotonic() + MAIN_LOOP_APPLY_TIMEOUT
        while not done.wait(0.1):
            try:
                self.cancellation_point()
            except Interrupted:
                state['abandoned'] = True
                raise
            if time.monotonic() > deadline:
                state['abandoned'] = True
                raise MainLoopStalled(
                    "main loop did not run the apply callback within "
                    "%ss" % MAIN_LOOP_APPLY_TIMEOUT)
        if state['error'] is not None:
            raise state['error']
        return state['value']

    def _add_task_if_missing(self, task: Task) -> None:
        """Main-thread half of set_task: publish a local task to the
        datastore if it is not there yet."""
        with self.datastore.mutex:
            if task.id not in self.datastore.tasks.lookup:
                self.datastore.tasks.add(task)

    def _do_periodic_import(self) -> None:
        logger.info("Running periodic import")
        start = datetime.now()
        self._refresh_calendar_list()
        # browsing calendars
        counts = {'created': 0, 'updated': 0, 'unchanged': 0, 'deleted': 0,
                  'failed': 0}
        for cal_url, calendar in self._cache.calendars:
            # retrieving todos and updating various cache
            logger.info('Fetching todos from %r', cal_url)
            self._import_calendar_todos(calendar, start, counts)
        if logger.isEnabledFor(logging.INFO):
            for key, value in counts.items():
                if value:
                    logger.info('LOCAL %s %d tasks', key, value)
        self._parameters["is-first-run"] = False
        self._cache.initialized = True

    def _set_task(self, task: Task) -> None:
        logger.debug('set_task todo for %r', task.id)
        todo, calendar = self._get_todo_and_calendar(task)
        if not calendar:
            logger.info("%r has no calendar to be synced with", task)
            return
        if todo and todo.parent.url != calendar.url:  # switch calendar
            self._remove_todo(UID_FIELD.get_dav(todo), todo)
            self._create_todo(task, calendar)
        elif todo:  # found one, saving it
            if not Translator.should_sync(task, self.namespace, todo):
                logger.debug('insufficient change, ignoring set_task call')
                return
            # A real change is going out: bump SEQUENCE now (RFC 5545 says
            # SEQUENCE increments on a significant revision, not on every
            # write). Doing it here -- and only here -- avoids the import/
            # export loop where an echo of a remote change kept incrementing
            # SEQUENCE past the server value on every sync cycle.
            seq_value = SEQUENCE.get_gtg(task, self.namespace)
            SEQUENCE.write_gtg(task, seq_value + 1, self.namespace)
            # updating vtodo content
            Translator.fill_vtodo(task, calendar.name, self.namespace,
                                  todo.instance.vtodo)
            logger.info('SYNCING updating todo %r', todo)
            try:
                todo.save()
            except caldav.lib.error.DAVError:
                logger.exception('Something went wrong while updating '
                                 '%r => %r', task, todo)
        else:  # creating from task
            self._create_todo(task, calendar)

    def _remove_task(self, tid: str) -> None:
        todo = self._cache.get_todo(str(tid))
        if todo:
            parent_ids = [uid_to_task_id(uid)
                          for uid in PARENT_FIELD.get_dav(todo)]
            self._remove_todo(str(tid), todo)
            self._push_parents(parent_ids)
        else:
            # Not an error: the task may never have reached the server
            # or may belong to another calendar. Nothing to delete.
            logger.info("No known todo for task(%s), nothing to remove", tid)

    def _parent_ids(self, task: Task) -> set:
        """Ids of the task's local parent and of its parent on the
        server, which differ when the task was moved."""
        ids = {task.parent.id} if task.parent else set()
        todo = self._cache.get_todo(UID_FIELD.get_gtg(task))
        if todo:
            ids.update(uid_to_task_id(uid)
                       for uid in PARENT_FIELD.get_dav(todo))
        return ids

    def _push_parents(self, parent_ids) -> None:
        """A parent's DESCRIPTION lists its subtasks ('[ ] title'): push
        the parents after a subtask change, or their server text goes stale
        and replaces their content at the next import. Only parents already
        on the server; _set_task skips those whose text did not change."""
        for parent_id in parent_ids:
            parent = self.datastore.tasks.lookup.get(parent_id)
            if parent and self._cache.get_todo(UID_FIELD.get_gtg(parent)):
                try:
                    self._set_task(parent)
                except Interrupted:
                    raise
                except Exception:
                    # not the subtask's failure: retry the parent on its own
                    logger.exception("Pushing parent %s failed, queued",
                                     parent_id)
                    self.queue_set_task(parent_id)

    #
    # Dav functions
    #

    def _create_todo(self, task: Task, calendar: iCalendar):
        logger.info('SYNCING creating todo for %r', task)
        new_todo, new_vtodo = None, Translator.fill_vtodo(
            task, calendar.name, self.namespace)
        try:
            new_todo = calendar.add_todo(new_vtodo.serialize())
        except caldav.lib.error.DAVError:
            logger.exception('Something went wrong while creating '
                             '%r => %r', task, new_todo)
            return
        uid = UID_FIELD.get_dav(todo=new_todo)
        self._cache.set_todo(new_todo, str(uid_to_task_id(uid)))

    def _remove_todo(self, uid: str, todo: iCalendar) -> None:
        logger.info('SYNCING removing todo for Task(%s)', uid)
        self._cache.del_todo(str(uid_to_task_id(uid)))  # cleaning cache
        try:  # deleting through caldav
            todo.delete()
        except caldav.lib.error.NotFoundError:
            # Already gone server-side: the goal (the todo no longer
            # exists) is reached, deletion is idempotent.
            logger.info('Todo for Task(%s) already gone from server', uid)
        except caldav.lib.error.DAVError:
            logger.exception('Something went wrong while deleting %r => %r',
                             uid, todo)

    def _refresh_calendar_list(self):
        """Will browse calendar list available after principal call and cache
        them.

        Auth and network failures raised here (principal() hits the server)
        are classified and reported by do_periodic_import so the whole
        backend has a single, consistent error path -- see _dav_failure_errno.
        """
        principal = self._dav_client.principal()
        for calendar in principal.calendars():
            self._cache.set_calendar(calendar)

    def _plan_missing_task_action(self, uid: str, calendar_tasks: dict,
                                  import_started_on: datetime):
        """For a task the calendar fetch did not return, decide what the
        apply phase should do about it.

        Runs on the worker thread: it may hit the network (refetching
        one todo from the server) but must not mutate anything. Returns
        None (leave the task alone), ('delete', uid) or
        ('update', task, todo) -- applied by _apply_calendar_import.
        """
        task = calendar_tasks[uid]
        if import_started_on < task.date_added:
            # created locally while the fetch was in flight
            return None
        # On first run every todo was fetched, completed included: a
        # task we did not see is gone from the server.
        if not self._cache.initialized:
            return ('delete', uid)
        # Later runs skip completed todos, so missing a closed task is
        # normal; an active one however should have been fetched.
        if task.status != TaskStatus.ACTIVE:
            return None
        __, calendar = self._get_todo_and_calendar(task)
        if not calendar:
            logger.warning("Couldn't find calendar for %r", task)
            return None
        try:  # fetching the missing todo from the server
            todo = calendar.todo_by_uid(remote_uid(task, self.namespace))
        except caldav.lib.error.NotFoundError:
            return ('delete', uid)
        return ('update', task, todo)

    @staticmethod
    def _denorm_children_on_vtodos(todos: list):
        # NOTE: GTG.core.task.Task.set_parent seems buggy so we can't use it
        # Default caldav specs usually only specifies parent, here we use it
        # to mark all the children
        children_by_parent = defaultdict(list)
        for todo in todos:
            parent = PARENT_FIELD.get_dav(todo)
            if parent:
                children_by_parent[parent[0]].append(todo)
        todos_by_uid = {UID_FIELD.get_dav(todo): todo for todo in todos}
        for uid, children in children_by_parent.items():
            if uid not in todos_by_uid:
                continue
            vtodo = todos_by_uid[uid].instance.vtodo
            children.sort(key=lambda v: str(SORT_ORDER.get_dav(v)) or '')
            CHILDREN_FIELD.write_dav(vtodo, [UID_FIELD.get_dav(child)
                                             for child in children])

    @staticmethod
    def _quarantine_unparsable_todos(todos: list, counts: dict) -> list:
        """Filter out todos whose data cannot be parsed.

        Calendars are written to by many clients and may contain
        malformed objects (#1312: a bad folded line gluing PRIORITY
        onto a datetime value). Parsing is lazy: force it here, object
        by object, so that a single broken VTODO is skipped and logged
        instead of aborting the import for the whole calendar. This is
        a last-resort error boundary, hence the broad except: whatever
        goes wrong with one object must not take the backend down."""
        healthy = []
        for todo in todos:
            try:
                todo.instance  # force lazy parsing
            except Exception:
                # logging the URL, not the UID: the UID may be exactly
                # what could not be parsed
                logger.warning('Skipping unparsable todo at %r',
                               getattr(todo, 'url', None), exc_info=True)
                counts['failed'] += 1
                continue
            healthy.append(todo)
        return healthy

    def _import_calendar_todos(self, calendar: iCalendar,
                               import_started_on: datetime, counts: dict):
        """Sync one calendar, in two phases (#1359).

        Fetch phase, on the calling worker thread: all the network I/O
        (downloading the calendar's todos, refetching individually the
        ones that look missing) and the read-only planning derived from
        it. Apply phase, marshalled to the main thread as one block per
        calendar: every datastore and Task mutation. One block per
        calendar keeps the marshalling overhead low while bounding how
        long each main loop iteration spends applying.
        """
        # -- fetch phase (worker thread: network I/O, no mutations) --
        # GTG does its own hierarchical sort in the apply phase
        # (__sort_todos) and never uses the order returned by the
        # library. An empty sort_keys also keeps the library from
        # eagerly parsing every object just to sort them: with the
        # default keys, one malformed VTODO on the server aborts the
        # whole import (#1312).
        todos = calendar.todos(include_completed=not self._cache.initialized,
                               sort_keys=())
        todos = self._quarantine_unparsable_todos(todos, counts)
        todo_uids = {str(uid_to_task_id(uid))
                     for uid in (UID_FIELD.get_dav(todo) for todo in todos)
                     if uid}

        # Tasks linked to this calendar that the fetch did not return:
        # decide -- and refetch from the server when needed -- here on
        # the worker; mutate only in the apply phase below.
        calendar_tasks = dict(self._get_calendar_tasks(calendar))
        missing_plan = []
        for uid in set(calendar_tasks).difference(todo_uids):
            action = self._plan_missing_task_action(uid, calendar_tasks,
                                                    import_started_on)
            if action is not None:
                missing_plan.append(action)

        self._denorm_children_on_vtodos(todos)

        # -- apply phase (main thread: mutations, no network I/O) --
        self._run_in_main(self._apply_calendar_import,
                          todos, missing_plan, counts)

    def _apply_calendar_import(self, todos: list, missing_plan: list,
                               counts: dict) -> None:
        """Apply one calendar's sync outcome to the datastore.

        Runs on the main thread (via _run_in_main): this is where tasks
        are created, updated, deleted and re-parented, where Task
        GObject properties change and where the GTK sorters react --
        which is exactly why none of it may happen on a worker thread
        (#1359). No network I/O belongs here: everything remote was
        fetched by _import_calendar_todos beforehand. The mutex keeps
        serializing us with the backend worker threads' reads.
        """
        with self.datastore.mutex:
            # Deletions and forced refreshes decided by
            # _plan_missing_task_action, applied before the import loop
            # as the historical order did.
            gone_uids = {action[1] for action in missing_plan
                         if action[0] == 'delete'}
            for action in missing_plan:
                if action[0] == 'delete':
                    __, uid = action
                    counts['deleted'] += 1
                    self._cache.del_todo(uid)
                    self._remove_gone_task(UUID(uid), gone_uids)
                else:  # ('update', task, todo)
                    __, task, todo = action
                    result = self._update_task(task, todo, force=True)
                    counts[result] += 1

            for todo in self.__sort_todos(todos):
                uid = UID_FIELD.get_dav(todo)
                if not uid:  # RFC 5545 requires a UID, but stay safe
                    logger.warning('Skipping todo without UID: %r', todo)
                    continue
                tid = uid_to_task_id(uid)
                self._cache.set_todo(todo, str(tid))
                # Updating and creating task according to todos
                task = self.datastore.tasks.lookup.get(tid)
                if not task:  # not found, creating it
                    self._forget_import_removal(tid)
                    task = Task(id=tid, title='')
                    Translator.fill_task(todo, task, self.namespace,
                                         self.datastore)
                    self.datastore.tasks.add(task)
                    counts['created'] += 1
                else:
                    result = self._update_task(task, todo)
                    counts[result] += 1
                # wire hierarchy with real Task objects; __sort_todos
                # guarantees parents are imported first. Conservative:
                # links are only created, never changed nor removed here.
                parent_uids = PARENT_FIELD.get_dav(todo)
                if parent_uids and task.parent is None:
                    parent_task = self.datastore.tasks.lookup.get(
                        uid_to_task_id(parent_uids[0]))
                    if parent_task:
                        self.datastore.tasks.parent(tid, parent_task.id)
                if logger.isEnabledFor(logging.DEBUG):
                    if Translator.should_sync(task, self.namespace, todo):
                        logger.warning("Shouldn't be diff for %r", uid)

    def _remove_gone_task(self, tid: UUID, gone_uids: set) -> None:
        """Remove locally a task whose todo is gone from the server.

        Subtasks not themselves gone from the server (gone_uids) are
        detached first, so the cascade of the removal does not take
        them along. Every task removed is recorded so that remove_task
        does not push its removal back.
        """
        task = self.datastore.tasks.lookup.get(tid)
        if task is None:  # already removed along with its parent
            return
        to_walk, removed = [task], []
        while to_walk:
            current = to_walk.pop()
            removed.append(str(current.id))
            for child in list(current.children):
                if str(child.id) in gone_uids:
                    to_walk.append(child)
                else:
                    self.datastore.tasks.unparent(child.id)
        # recorded before the removal: its 'removed' signals may start
        # the setting thread right away
        self._import_removed.update(removed)
        parent = task.parent
        self.datastore.tasks.remove(tid)
        if (parent and str(parent.id) not in gone_uids
                and self._cache.get_todo(UID_FIELD.get_gtg(parent))):
            # its DESCRIPTION still lists the removed subtask; only a
            # parent already on the server, never create one here
            self.queue_set_task(parent.id)

    def _forget_import_removal(self, tid: UUID) -> None:
        """The import is re-creating a task it removed earlier in this
        cycle (todo moved to another calendar): drop the echo of that
        removal still queued, so that a later deletion by the user is
        pushed instead of being skipped."""
        if str(tid) not in self._import_removed:
            return
        try:
            self.to_remove.remove(tid)
        except (ValueError, IndexError):
            # not queued (ValueError), or the setting thread popped from
            # the queue during the scan (IndexError, 'deque mutated'):
            # nothing was removed, leave the entry to remove_task
            return
        self._import_removed.discard(str(tid))

    def _update_task(self, task: Task, todo: iCalendar, force: bool = False):
        if not force:
            task_seq = SEQUENCE.get_gtg(task, self.namespace)
            todo_seq = SEQUENCE.get_dav(todo)
            if task_seq >= todo_seq:
                return 'unchanged'
        Translator.fill_task(todo, task, self.namespace, self.datastore)
        return 'updated'

    def __sort_todos(self, todos: list, max_depth: int = 500):
        """For a given list of todos, will return first the one without parent
        and then go deeper in the tree by browsing the tree."""
        loop = 0
        known_todos = set()  # type: set
        while len(known_todos) < len(todos):
            loop += 1
            for todo in todos:
                uid = UID_FIELD.get_dav(todo)
                if uid in known_todos:
                    continue
                parents = PARENT_FIELD.get_dav(todo)
                if (not parents  # no parent mean no relationship on build
                        or parents[0] in known_todos  # already known parent
                        or self.datastore.tasks.lookup.get(
                            uid_to_task_id(uid))):  # already known uid
                    yield todo
                    known_todos.add(uid)
            if loop >= MAX_CALENDAR_DEPTH:
                stuck = [t for t in todos
                         if UID_FIELD.get_dav(t) not in known_todos]
                stuck_uids = [UID_FIELD.get_dav(t) or '<no-uid>'
                              for t in stuck]
                logger.error(
                    "Too deep, %dth recursion isn't allowed; importing "
                    "%d todo(s) whose parent never resolved, without "
                    "hierarchy: %s", loop, len(stuck), ', '.join(stuck_uids))
                yield from stuck
                break

    def _get_calendar_tasks(self, calendar: iCalendar):
        """Getting all tasks that has the calendar tag"""
        # lookup holds every task; data only holds toplevel ones, and
        # iterating it would hide subtasks from the deletion detection.
        # This runs on the worker thread while the main thread may add or
        # remove tasks (#1359): walk a snapshot, not the live dict, or
        # the walk aborts with "dictionary changed size during iteration".
        for task in list(self.datastore.tasks.lookup.values()):
            if CATEGORIES.has_calendar_tag(task, calendar):
                yield str(task.id), task

    #
    # Utility methods
    #

    def _get_todo_and_calendar(self, task: Task):
        """For a given task, try to get the todo out of the cache and figures
        out its calendar if one is linked to it"""
        todo, calendar = self._cache.get_todo(UID_FIELD.get_gtg(task)), None
        # lookup by task
        for __, calendar in self._cache.calendars:
            if CATEGORIES.has_calendar_tag(task, calendar):
                logger.debug('Found from task tag %r and %r', todo, calendar)
                return todo, calendar
        cname = task.get_attribute('calendar_name', namespace=self.namespace)
        curl = task.get_attribute("calendar_url", namespace=self.namespace)
        if curl or cname:
            calendar = self._cache.get_calendar(name=cname, url=curl)
            if calendar:
                logger.debug('Found from task attr %r and %r', todo, calendar)
                return todo, calendar
        if todo and getattr(todo, 'parent', None):
            logger.debug('Found from todo %r and %r', todo, todo.parent)
            return todo, todo.parent
        # fallback: use configured default calendar, or first available
        default_calendar = self._cache.get_calendar(name=self._parameters.get('default-calendar', 'gtg'))
        if not default_calendar:
            for __, default_calendar in self._cache.calendars:
                break
        if default_calendar:
            logger.debug('No calendar found, using default %r', default_calendar)
            return todo, default_calendar
        return None, None

    @property
    def namespace(self):
        return f"caldav:{self._parameters['service-url']}"


class Field:
    """ Basic field representation.

    Allows to extract neutral values from GTG Task (attributes in integer or
    tags without '@' for example) and from vTodo (translated datetime).
    """

    def __init__(self, dav_name: str,
                 task_get_func_name: str, task_set_func_name: str,
                 ignored_values: list = None):
        self.dav_name = dav_name
        self.task_get_func_name = task_get_func_name
        self.task_set_func_name = task_set_func_name
        self.ignored_values = ignored_values or ['', 'None', None]

    def _is_value_allowed(self, value):
        return value not in self.ignored_values

    # Mapping: old method names -> Task property names (new core)
    PROPERTY_GET_MAP = {
        'get_title':               'title',
        'get_excerpt':             'content',
        'get_uuid':                'id',
        'get_start_date':          'date_start',
        'get_due_date_constraint': 'date_due',
        'get_closed_date':         'date_closed',
        'get_added_date':          'date_added',
        'get_modified':            'date_modified',
    }

    PROPERTY_SET_MAP = {
        'set_uuid':        None,
        'set_text':        'content',
        'set_start_date':  'date_start',
        'set_due_date':    'date_due',
        'set_closed_date': 'date_closed',
        'set_added_date':  'date_added',
        'set_modified':    'date_modified',
        'set_tags':        None,
        'set_parent':      None,
        'remove_parent':   None,
    }

    def get_gtg(self, task: Task, namespace: str = None):
        "Extract value from GTG.core.task.Task according to specified getter"
        name = self.task_get_func_name
        if name in self.PROPERTY_GET_MAP:
            value = getattr(task, self.PROPERTY_GET_MAP[name])
            if name == 'get_uuid':
                return str(value)
            return value
        if name == 'get_tags_name':
            return [t.name for t in task.tags]
        if name == 'get_parents':
            if not task.parent:
                return []
            return [remote_uid(task.parent, namespace)]
        if name == 'get_children':
            return [remote_uid(child, namespace) for child in task.children]
        # Fallback: call as method (e.g. get_status)
        attr = getattr(task, name)
        return attr() if callable(attr) else attr

    def clean_dav(self, vtodo: iCalendar):
        """Will remove existing conflicting value from vTodo object"""
        vtodo.contents.pop(self.dav_name, None)

    def write_dav(self, vtodo: iCalendar, value):
        """will clean and write new value to vtodo object"""
        self.clean_dav(vtodo)
        vtodo_val = vtodo.add(self.dav_name)
        vtodo_val.value = value
        return vtodo_val

    def set_dav(self, task: Task, vtodo: iCalendar, namespace: str) -> None:
        """Will extract value from GTG.core.task.Task and set it to vTodo"""
        value = self.get_gtg(task, namespace)
        if self._is_value_allowed(value):
            self.write_dav(vtodo, value)
        else:
            self.clean_dav(vtodo)

    def get_dav(self, todo=None, vtodo=None):
        "Extract value from vTodo according to specified dav key name"
        if todo:
            vtodo = todo.instance.vtodo
        value = vtodo.contents.get(self.dav_name)
        if value:
            return value[0].value

    def write_gtg(self, task: Task, value, namespace: str = None):
        """Will write new value to GTG.core.task.Task"""
        name = self.task_set_func_name
        if name in self.PROPERTY_SET_MAP:
            prop = self.PROPERTY_SET_MAP[name]
            if prop is not None:
                setattr(task, prop, value)
            return
        # Fallback: call as method (e.g. set_title, set_status)
        attr = getattr(task, name)
        if callable(attr):
            return attr(value)
        else:
            setattr(task, name, value)

    def set_gtg(self, todo: iCalendar, task: Task,
                namespace: str = None) -> None:
        """Will extract value from vTodo and set it to GTG.core.task.Task"""
        if not self.task_set_func_name:
            return
        value = self.get_dav(todo)
        if self._is_value_allowed(value):
            self.write_gtg(task, value, namespace)

    def is_equal(self, task: Task, namespace: str, todo=None, vtodo=None):
        assert todo is not None or vtodo is not None
        dav = self.get_dav(todo, vtodo)
        gtg = self.get_gtg(task, namespace)
        if dav != gtg:
            logger.debug('%r has differing values (DAV) %r!=%r (GTG)',
                         self, gtg, dav)
            return False
        return True

    def __repr__(self):
        return f"<{self.__class__.__name__}({self.dav_name})>"

    @classmethod
    def _browse_subtasks(cls, task: Task):
        yield task
        for subtask in task.children:
            yield from cls._browse_subtasks(subtask)


class DateField(Field):
    """Offers translation for datetime field.
    Datetime are :
     * naive and at local timezone when in GTG
     * naive or not at UTC timezone from CalDAV
    """
    FUZZY_MARK = 'GTGFUZZY'

    def __init__(self, dav_name: str,
                 task_get_func_name: str, task_set_func_name: str):
        super().__init__(
            dav_name, task_get_func_name, task_set_func_name,
            ['', None, 'None', Date.no_date()])

    @staticmethod
    def _normalize(value):
        try:
            if value.year == 9999:
                return None
            if getattr(value, 'microsecond'):
                value = value.replace(microsecond=0)
        except AttributeError:
            pass
        return value

    @staticmethod
    def _get_dt_for_dav_writing(value):
        if isinstance(value, Date):
            if value.accuracy is Accuracy.fuzzy:
                return str(value), value.dt_by_accuracy(Accuracy.date)
            if value.accuracy in {Accuracy.timezone, Accuracy.datetime,
                                  Accuracy.date}:
                return '', value.dt_value
        return '', value

    def write_dav(self, vtodo: iCalendar, value):
        "Writing datetime as UTC naive"
        fuzzy_value, value = self._get_dt_for_dav_writing(value)
        if isinstance(value, datetime):
            value = self._normalize(value)
            if not value.tzinfo:  # considering naive is local tz
                value = value.replace(tzinfo=LOCAL_TIMEZONE)
            if value.tzinfo != UTC:  # forcing UTC for value to write on dav
                value = (value - value.utcoffset()).replace(tzinfo=UTC)
        vtodo_val = super().write_dav(vtodo, value)
        if isinstance(value, date) and not isinstance(value, datetime):
            vtodo_val.params['VALUE'] = ['DATE']
        if fuzzy_value:
            vtodo_val.params[self.FUZZY_MARK] = [fuzzy_value]
        return vtodo_val

    def get_dav(self, todo=None, vtodo=None) -> Date:
        """Transforming to local naive,
        if original value MAY be naive and IS assuming UTC"""
        value = super().get_dav(todo, vtodo)
        if todo:
            vtodo = todo.instance.vtodo
        todo_value = vtodo.contents.get(self.dav_name)
        if todo_value and todo_value[0].params.get(self.FUZZY_MARK):
            return Date(todo_value[0].params[self.FUZZY_MARK][0])
        if isinstance(value, (date, datetime)):
            value = self._normalize(value)
        try:
            return Date(value)
        except ValueError:
            logger.error("Coudln't translate value %r", value)
            return Date.no_date()

    def get_gtg(self, task: Task, namespace: str = None):
        gtg_date = super().get_gtg(task, namespace)
        if isinstance(gtg_date, Date):
            if gtg_date.accuracy in {Accuracy.date, Accuracy.timezone,
                                     Accuracy.datetime}:
                return Date(self._normalize(gtg_date.dt_value))
            return gtg_date
        return Date(self._normalize(gtg_date))


class UTCDateTimeField(DateField):

    @staticmethod
    def _get_dt_for_dav_writing(value):
        if isinstance(value, Date):
            if value.accuracy is Accuracy.timezone:
                return '', value.dt_value
            if value.accuracy is Accuracy.fuzzy:
                return str(value), value.dt_by_accuracy(Accuracy.timezone)
        else:
            value = Date(value)
        return '', value.dt_by_accuracy(Accuracy.timezone)


class Status(Field):
    DEFAULT_STATUS = (TaskStatus.ACTIVE, 'NEEDS-ACTION')
    _status_mapping = ((TaskStatus.ACTIVE, 'NEEDS-ACTION'),
                       (TaskStatus.ACTIVE, 'IN-PROCESS'),
                       (TaskStatus.DISMISSED, 'CANCELLED'),
                       (TaskStatus.DONE, 'COMPLETED'))

    def _translate(self, gtg_value=None, dav_value=None):
        for gtg_status, dav_status in self._status_mapping:
            if gtg_value == gtg_status or dav_value == dav_status:
                return gtg_status, dav_status
        return self.DEFAULT_STATUS

    def write_dav(self, vtodo: iCalendar, value):
        self.clean_dav(vtodo)
        vtodo.add(self.dav_name).value = value

    def get_gtg(self, task: Task, namespace: str = None) -> str:
        active, done = 0, 0
        for subtask in self._browse_subtasks(task):
            if subtask.is_active:
                active += 1
            elif subtask.status == TaskStatus.DONE:
                done += 1
            if active and done:
                return 'IN-PROCESS'
        if active:
            return 'NEEDS-ACTION'
        if done:
            return 'COMPLETED'
        return 'CANCELLED'

    def get_dav(self, todo=None, vtodo=None) -> str:
        return self._translate(dav_value=super().get_dav(todo, vtodo))[1]

    def write_gtg(self, task: Task, value, namespace: str = None):
        status = self._translate(dav_value=value, gtg_value=value)[0]
        # Applying the status through Task.set_status() would overwrite
        # date_closed with today (the COMPLETED field owns that value),
        # propagate the status to every subtask and trigger the
        # recurrence duplication logic. A sync must do none of that:
        # set the properties directly, like the XML loader does.
        task.status = status
        task.is_active = (status == TaskStatus.ACTIVE)
        if status == TaskStatus.ACTIVE:
            # A reopened todo carries no COMPLETED field anymore, so
            # the date field leaves the stale value in place: clear it.
            task.date_closed = Date.no_date()


class PercentComplete(Field):

    def get_gtg(self, task: Task, namespace: str = None) -> str:
        total_cnt, done_cnt = 0, 0
        for subtask in self._browse_subtasks(task):
            if subtask.status != TaskStatus.DISMISSED:
                total_cnt += 1
                if subtask.status == TaskStatus.DONE:
                    done_cnt += 1
        if total_cnt:
            return str(int(100 * done_cnt / total_cnt))
        return '0'


class Categories(Field):
    CAT_SPACE = '_'
    # A server category may carry characters GTG's inline tag marker
    # cannot (colons, quotes, ...). The historical contract only maps
    # spaces to '_' and back, which is exactly reversible, so the
    # server data survives the round trip untouched. Mapping *every*
    # unsafe character onto '_' (as a previous fix did) is not
    # reversible: '_' comes back as a space and the original category
    # is overwritten on the server (#1305). Keeping richer names out
    # of the task text is the editor's job (insert_tags only writes
    # tags its parser reads back identically); the tag store itself
    # accepts any name.

    @classmethod
    def to_tag(cls, category, prefix=''):
        return f"{prefix}{category.replace(' ', cls.CAT_SPACE)}"

    def get_gtg(self, task: Task, namespace: str = None) -> list:
        return [tag_name.lstrip('@').replace(self.CAT_SPACE, ' ')
                for tag_name in super().get_gtg(task)
                if not tag_name.lstrip('@').startswith(DAV_TAG_PREFIX)]

    def get_dav(self, todo=None, vtodo=None):
        if todo:
            vtodo = todo.instance.vtodo
        value_list = []
        for sub_value in vtodo.contents.get(self.dav_name, []):
            for value in sub_value.value:
                value = self.to_tag(value).strip()
                if value and self._is_value_allowed(value):
                    value_list.append(self.to_tag(value))
        return value_list

    def set_gtg(self, todo: iCalendar, task: Task,
                namespace: str = None) -> None:
        remote_tags = [self.to_tag(categ) for categ in self.get_dav(todo)]
        local_tags = set(tag_name for tag_name in super().get_gtg(task))
        for to_add in set(remote_tags).difference(local_tags):
            task.add_tag(to_add)
        for to_delete in local_tags.difference(remote_tags):
            task.remove_tag(to_delete)
        # task.tags is a set in the new core, ordering is not supported

    def get_calendar_tag(self, calendar: iCalendar) -> str:
        return self.to_tag(calendar.name, DAV_TAG_PREFIX)

    def has_calendar_tag(self, task: Task, calendar: iCalendar) -> bool:
        return self.get_calendar_tag(calendar) in [t.name for t in task.tags]


class AttributeField(Field):

    def get_gtg(self, task: Task, namespace: str = None) -> str:
        return task.get_attribute(self.dav_name, namespace=namespace)

    def write_gtg(self, task: Task, value, namespace: str = None):
        task.set_attribute(self.dav_name, value, namespace=namespace)

    def set_gtg(self, todo: iCalendar, task: Task,
                namespace: str = None) -> None:
        value = self.get_dav(todo)
        if self._is_value_allowed(value):
            self.write_gtg(task, value, namespace)


class Sequence(AttributeField):

    def get_gtg(self, task: Task, namespace: str = None):
        try:
            return int(super().get_gtg(task, namespace) or '0')
        except ValueError:
            return 0

    def get_dav(self, todo=None, vtodo=None):
        try:
            return int(super().get_dav(todo, vtodo) or 0)
        except ValueError:
            return 0

    def set_dav(self, task: Task, vtodo: iCalendar, namespace: str):
        try:
            self.write_dav(vtodo, str(self.get_gtg(task, namespace)))
        except ValueError:
            self.write_dav(vtodo, '1')


class Description(Field):
    HASH_PARAM = 'GTGCNTMD5'
    XML_TAGS = ['<content>', '</content>', '<tag>', '</tag>']

    @staticmethod
    def _get_content_hash(content: str) -> str:
        return md5(content.encode('utf8')).hexdigest()

    def get_dav(self, todo=None, vtodo=None) -> tuple:
        if todo:
            vtodo = todo.instance.vtodo
        desc = vtodo.contents.get(self.dav_name)
        if desc:
            hash_val = desc[0].params.get(self.HASH_PARAM)
            hash_val = hash_val[0] if hash_val else None
            return hash_val, desc[0].value
        return None, ''

    def get_gtg(self, task: Task, namespace: str = None) -> tuple:
        description = self._extract_plain_text(task)
        return self._get_content_hash(description), description

    def is_equal(self, task: Task, namespace: str, todo=None, vtodo=None):
        gtg_hash, gtg_value = self.get_gtg(task, namespace)
        dav_hash, dav_value = self.get_dav(todo, vtodo)
        if dav_hash == gtg_hash:
            logger.debug('%r calculated hash matches', self)
            return True
        if gtg_value == dav_value:
            logger.debug('%r matching values', self)
            return True
        logger.debug('%r differing (%r!=%r) and (%r!=%r)',
                     self, gtg_hash, dav_hash, gtg_value, dav_value)
        return False

    def write_gtg(self, task: Task, value, namespace: str = None):
        hash_, text = value
        if hash_ and hash_ == self._get_content_hash(task.content):
            logger.debug('not writing %r from vtodo, hash matches', task)
            return
        return super().write_gtg(task, text)

    @classmethod
    def __clean_first_line(cls, line):
        """Removing tags and commas after them from first line of content"""
        new_line = ''
        for split in TAG_REGEX.split(line):
            if split is None:
                continue
            if split.startswith(','):  # removing commas
                split = split[1:]
            if split.strip():
                if new_line:
                    new_line += ' '
                new_line += split.strip()
        return new_line

    def _extract_plain_text(self, task: Task) -> str:
        """Will extract plain text from task content, replacing subtask
        referenced in the text by their proper titles"""
        result, content = '', task.content
        for line_no, line in enumerate(content.splitlines()):
            for tag in self.XML_TAGS:
                while tag in line:
                    line = line.replace(tag, '')

            if line_no == 0:  # is first line, striping all tags on first line
                new_line = self.__clean_first_line(line)
                if new_line:
                    result += new_line + '\n'
            elif line.startswith('{!') and line.endswith('!}'):
                tid = line[2:-2].strip()
                subtask = next((child for child in task.children
                                if str(child.id) == tid), None)
                if not subtask:
                    continue
                if subtask.status == TaskStatus.DONE:
                    result += f"[x] {subtask.title}\n"
                else:
                    result += f"[ ] {subtask.title}\n"
            else:
                result += line.strip() + '\n'
        return result.strip()

    def write_dav(self, vtodo: iCalendar, value: tuple):
        hash_, content = value
        vtodo_val = None
        if content:
            vtodo_val = super().write_dav(vtodo, content)
            vtodo_val.params[self.HASH_PARAM] = [hash_]
        else:
            self.clean_dav(vtodo)
        return vtodo_val


class RelatedTo(Field):
    # when related-to reltype isn't specified, assuming :
    DEFAULT_RELTYPE = 'PARENT'

    def __init__(self, *args, task_remove_func_name: str = None, reltype: str,
                 **kwargs):
        super().__init__(*args, **kwargs)
        self.task_remove_func_name = task_remove_func_name
        self.reltype = reltype.upper()

    def _fit_reltype(self, sub_value):
        reltype = sub_value.params.get('RELTYPE') or [self.DEFAULT_RELTYPE]
        return len(reltype) == 1 and reltype[0] == self.reltype

    def clean_dav(self, vtodo: iCalendar):
        value = vtodo.contents.get(self.dav_name)
        if value:
            index_to_remove = []
            for index, sub_value in enumerate(value):
                if self._fit_reltype(sub_value):
                    index_to_remove.append(index)
            for index in sorted(index_to_remove, reverse=True):
                value.pop(index)

    def write_dav(self, vtodo: iCalendar, value):
        self.clean_dav(vtodo)
        for related_uid in value:
            related = vtodo.add(self.dav_name)
            related.value = related_uid
            related.params['RELTYPE'] = [self.reltype]

    def get_dav(self, todo=None, vtodo=None):
        if todo:
            vtodo = todo.instance.vtodo
        value = vtodo.contents.get(self.dav_name)
        result = []
        if value:
            for sub_value in value:
                if self._fit_reltype(sub_value):
                    result.append(sub_value.value)
        return result

    @staticmethod
    def __sort_key(uids):
        def wrap(uid):
            if uid not in uids:
                return 0
            return uids.index(uid)
        return wrap

    def set_gtg(self, todo: iCalendar, task: Task,
                namespace: str = None) -> None:
        if self.get_dav(todo) == self.get_gtg(task, namespace):
            return  # do not edit if equal
        target_uids = self.get_dav(todo)
        gtg_uids = set(self.get_gtg(task, namespace))
        for value in set(target_uids).difference(gtg_uids):
            if not self.write_gtg(task, value, namespace):
                logger.error('FAILED writing Task.%s(%r, %r)',
                             self.task_set_func_name, task, value)
        if self.task_remove_func_name:
            for value in gtg_uids.difference(target_uids):
                getattr(task, self.task_remove_func_name)(value)
        task.children.sort(key=self.__sort_key(target_uids))

    def __repr__(self):
        return f"<{self.__class__.__name__}({self.reltype}, {self.dav_name})>"


class OrderField(Field):

    def get_gtg(self, task: Task, namespace: str = None):
        parent = task.parent
        if not parent:
            return
        # get_child_index() belonged to the pre-rewrite core; children
        # is now an ordered list on the parent. This raised
        # AttributeError on every push of a subtask, which is why
        # hierarchy only ever synced from the server, never to it.
        try:
            return parent.children.index(task)
        except ValueError:
            return None

    def set_dav(self, task: Task, vtodo: iCalendar, namespace: str) -> None:
        parent_index = self.get_gtg(task, namespace)
        if parent_index is not None:
            return self.write_dav(vtodo, str(parent_index))


class Recurrence(Field):
    DAV_DAYS = ['SU', 'MO', 'TU', 'WE', 'TH', 'FR', 'SA']
    # iCalendar FREQ -> GTG recurring term (see dates.py parsing)
    FREQ_TO_TERM = {'DAILY': 'day', 'WEEKLY': 'week',
                    'MONTHLY': 'month', 'YEARLY': 'year'}

    def get_gtg(self, task: Task, namespace: str = None) -> tuple:
        return task._is_recurring, task.recurring_term

    def get_dav(self, todo=None, vtodo=None) -> tuple:
        if todo:
            vtodo = todo.instance.vtodo
        value = vtodo.contents.get(self.dav_name)
        if not value:
            return False, None
        interval = value[0].params.get('INTERVAL')
        freq = value[0].params.get('FREQ')
        if interval and freq and interval[0] == '2' and freq[0] == 'DAILY':
            return True, 'other-day'
        if freq:
            term = self.FREQ_TO_TERM.get(freq[0])
            if term:
                return True, term
        return False, None

    def write_dav(self, vtodo: iCalendar, value: tuple):
        enabled, term = value
        self.clean_dav(vtodo)
        if not enabled:
            return
        assert term in {'day', 'other-day', 'week', 'month', 'year'}
        rrule = vtodo.add(self.dav_name)
        if term == 'other-day':
            rrule.params['FREQ'] = ['DAILY']
            rrule.params['INTERVAL'] = ['2']
        else:
            rrule.params['FREQ'] = [term.upper() + 'LY']
            start_date = DTSTART.get_dav(vtodo=vtodo)
            if term == 'week' and start_date:
                index = int(start_date.dt_value.strftime('%w'))
                rrule.params['BYDAY'] = self.DAV_DAYS[index]

    def write_gtg(self, task: Task, value, namespace: str = None):
        return getattr(task, self.task_set_func_name)(*value)


class DueDateField(DateField):

    def get_gtg(self, task: Task, namespace: str = None):
        """Enforcing Caldav restriction, due can't be before start"""
        due = super().get_gtg(task, namespace)
        start = DTSTART.get_gtg(task, namespace)
        if not due or not start:
            return due
        if due <= start:
            return start
        return due


DTSTART = DateField('dtstart', 'get_start_date', 'set_start_date')
UID_FIELD = Field('uid', 'get_uuid', 'set_uuid')
SEQUENCE = Sequence('sequence', '<fake attribute>', '')
CATEGORIES = Categories('categories', 'get_tags_name', 'set_tags',
                        ignored_values=[[]])
PARENT_FIELD = RelatedTo('related-to', 'get_parents', 'set_parent',
                         task_remove_func_name='remove_parent',
                         reltype='parent')
CHILDREN_FIELD = RelatedTo('related-to', 'get_children', 'add_child',
                           task_remove_func_name='remove_child',
                           reltype='child')
SORT_ORDER = OrderField('x-apple-sort-order', '', '')


class Translator:
    GTG_PRODID = "-//Getting Things Gnome//CalDAV Backend//EN"
    DTSTAMP_FIELD = UTCDateTimeField('dtstamp', '', '')
    fields = [Field('summary', 'get_title', 'set_title'),
              Description('description', 'get_excerpt', 'set_text'),
              DueDateField('due', 'get_due_date_constraint', 'set_due_date'),
              UTCDateTimeField(
                  'completed', 'get_closed_date', 'set_closed_date'),
              DTSTART,
              # Recurrence('rrule', 'get_recurring_term', 'set_recurring'),
              Status('status', 'get_status', 'set_status'),
              PercentComplete('percent-complete', 'get_status', ''),
              SEQUENCE, UID_FIELD, CATEGORIES, CHILDREN_FIELD,
              UTCDateTimeField('created', 'get_added_date', 'set_added_date'),
              UTCDateTimeField(
                  'last-modified', 'get_modified', 'set_modified')]

    @classmethod
    def _get_new_vcal(cls) -> iCalendar:
        vcal = iCalendar()
        vcal.add('PRODID').value = cls.GTG_PRODID
        vcal.add('vtodo')
        return vcal

    @classmethod
    def fill_vtodo(cls, task: Task, calendar_name: str, namespace: str,
                   vtodo: iCalendar = None) -> iCalendar:
        vcal = None
        if vtodo is None:
            vcal = cls._get_new_vcal()
            vtodo = vcal.vtodo
        # always write a DTSTAMP field to the `now`
        cls.DTSTAMP_FIELD.write_dav(vtodo, datetime.now(LOCAL_TIMEZONE))
        for field in cls.fields:
            if field.dav_name == 'uid' and UID_FIELD.get_dav(vtodo=vtodo):
                # not overriding if already set from cache
                continue
            field.set_dav(task, vtodo, namespace)
        # NOTE: discarding related-to parent from sync down
        # due to bug on set_parent
        PARENT_FIELD.set_dav(task, vtodo, namespace)
        SORT_ORDER.set_dav(task, vtodo, namespace)
        return vcal

    @classmethod
    def fill_task(cls, todo: iCalendar, task: Task, namespace: str, datastore):
        nmspc = {'namespace': namespace}
        for field in cls.fields:
            # Hierarchy and tags need real core objects (Task, Tag) and
            # datastore access: they are wired in the import loop and
            # right below, not through the generic string pipeline.
            if field in (CATEGORIES, PARENT_FIELD, CHILDREN_FIELD):
                continue
            field.set_gtg(todo, task, **nmspc)
        # tags from CATEGORIES: Tag objects must come from the datastore
        remote_tags = [CATEGORIES.to_tag(categ)
                       for categ in CATEGORIES.get_dav(todo)]
        local_tags = set(tag.name for tag in task.tags)
        for to_add in set(remote_tags).difference(local_tags):
            task.add_tag(datastore.tags.new(to_add))
        for to_delete in local_tags.difference(remote_tags):
            task.remove_tag(to_delete)
        task.set_attribute(REMOTE_UID_ATTR, UID_FIELD.get_dav(todo), **nmspc)
        task.set_attribute("url", str(todo.url), **nmspc)
        task.set_attribute("calendar_url", str(todo.parent.url), **nmspc)
        task.set_attribute("calendar_name", todo.parent.name, **nmspc)
        if not CATEGORIES.has_calendar_tag(task, todo.parent):
            tag = datastore.tags.new(CATEGORIES.get_calendar_tag(todo.parent))
            task.add_tag(tag)
        if not task.date_added:
            # CREATED is optional in RFC 5545, and Task() starts with no
            # added date. The core assumes every task has one: it
            # serializes an empty <added> and then asserts on reload.
            # Fall back on the modification date, which is always set,
            # rather than 'now' which would claim the task was created
            # during this import.
            task.date_added = task.date_modified
        return task

    @classmethod
    def changed_attrs(cls, task: Task, namespace: str, todo=None, vtodo=None):
        for field in cls.fields:
            if not field.is_equal(task, namespace, todo, vtodo):
                yield field

    @classmethod
    def should_sync(cls, task: Task, namespace: str, todo=None, vtodo=None):
        for field in cls.changed_attrs(task, namespace, todo, vtodo):
            if field.dav_name not in DAV_IGNORE:
                return True
        return False


class TodoCache:

    def __init__(self):
        self.calendars_by_name = {}
        self.calendars_by_url = {}
        self.todos_by_uid = {}
        self._initialized = False

    @property
    def initialized(self):
        return self._initialized

    @initialized.setter
    def initialized(self, value):
        if not value:
            raise ValueError("Can't uninitialize")
        self._initialized = True

    def get_calendar(self, name=None, url=None):
        assert name or url
        if name is not None:
            calendar = self.calendars_by_name.get(name)
            if calendar:
                return calendar
        if url is not None:
            calendar = self.calendars_by_name.get(url)
            if calendar:
                return calendar
        logger.error('no calendar for %r or %r', name, url)

    @property
    def calendars(self):
        for url, calendar in self.calendars_by_url.items():
            yield url, calendar

    def set_calendar(self, calendar):
        self.calendars_by_url[str(calendar.url)] = calendar
        self.calendars_by_name[calendar.name] = calendar

    def get_todo(self, uid):
        return self.todos_by_uid.get(uid)

    def set_todo(self, todo, uid):
        self.todos_by_uid[uid] = todo

    def del_todo(self, uid):
        self.todos_by_uid.pop(uid, None)
