# -----------------------------------------------------------------------------
# Getting Things GNOME! - a personal organizer for the GNOME desktop
# Copyright (c) - The Getting Things GNOME Team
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

"""The CalDAV import must not delete a task the server never confirmed.

A subtask typed under a synced task inherits its DAV_ calendar tag. If
its first push failed (refused by the server, quota, network) or had not
run yet when an import fetched the calendar, the import used to see a
task "missing from the server" and deleted it locally, with its content.
A failed push was not even retried: the DAVError was swallowed.
"""

from unittest import TestCase
from unittest.mock import Mock, patch

import requests
import vobject
from caldav.lib.error import NotFoundError, PutError

from GTG.backends.backend_caldav import (REMOTE_UID_ATTR, UID_FIELD, Backend,
                                         uid_to_task_id)
from GTG.backends.backend_signals import BackendSignals
from GTG.backends.generic_backend import MAX_SYNC_ATTEMPTS
from GTG.core.datastore import Datastore

ROOT_UID = '0b9d6b0e-5a43-4a8e-9d0e-6f4a3d1c2b10'
VTODO_ROOT = ("BEGIN:VTODO\r\n"
              "CREATED:20261201T100000Z\r\n"
              "DTSTAMP:20261201T100000Z\r\n"
              "LAST-MODIFIED:20261201T100000Z\r\n"
              "STATUS:NEEDS-ACTION\r\n"
              "SUMMARY:synced parent\r\n"
              "UID:" + ROOT_UID + "\r\n"
              "END:VTODO\r\n")
CAL_URL = 'https://my.fa.ke/cal/'
_MANGLED_LAUNCH = '_GenericBackend__try_launch_setting_thread'


@patch('GTG.backends.backend_caldav.is_connection_up', new=lambda: True)
@patch('GTG.backends.generic_backend.is_connection_up', new=lambda: True)
@patch.object(Backend, _MANGLED_LAUNCH, new=lambda self: None)
class UnconfirmedTaskTest(TestCase):
    """The setting thread is never started: tests drain the push queue
    explicitly with launch_setting_thread(), as the timer would."""

    def setUp(self):
        self.calendar = Mock()
        self.calendar.name, self.calendar.url = 'my calendar', CAL_URL
        self.root_todo = self._todo(VTODO_ROOT)
        self.server = [self.root_todo]  # what the calendar holds
        self.calendar.todos.side_effect = lambda **kw: list(self.server)
        self.calendar.add_todo.side_effect = self._server_accepts
        self.calendar.todo_by_uid.side_effect = self._todo_by_uid
        self.backend = self._make_backend(Datastore())
        self.backend.do_periodic_import()
        self.ds = self.backend.datastore
        self.root = self.ds.tasks.lookup[uid_to_task_id(ROOT_UID)]

    def _make_backend(self, datastore):
        """A backend attached to datastore, as at GTG startup: the
        data file is loaded before the backend is registered."""
        with patch('GTG.backends.backend_caldav.caldav.DAVClient') as dav:
            dav.return_value.principal.return_value.calendars\
                .return_value = [self.calendar]
            backend = Backend({
                'pid': 'test', 'service-url': 'unittest', 'username': 'u',
                'password': 'p', 'period': 1, 'is-first-run': False})
            backend.register_datastore(datastore)
            backend.initialize()
        return backend

    def _todo(self, raw):
        todo = Mock()
        todo.instance.vtodo = vobject.readOne(raw)
        todo.parent = self.calendar
        todo.url = CAL_URL + UID_FIELD.get_dav(todo) + '.ics'
        return todo

    def _server_accepts(self, ical):
        todo = self._todo(vobject.readOne(ical).vtodo.serialize())
        self.server.append(todo)
        return todo

    def _todo_by_uid(self, uid):
        for todo in self.server:
            if UID_FIELD.get_dav(todo) == uid:
                return todo
        raise NotFoundError('404 Not Found')

    def _new_subtask(self, title='typed in GTG, precious notes'):
        # what the datastore does when the user adds a subtask: the new
        # task inherits the parent's DAV_ tag and is queued for push
        task = self.ds.tasks.new(title, parent=self.root.id)
        self.backend.queue_set_task(task.id)
        return task

    def test_refused_push_is_kept_and_retried(self):
        task = self._new_subtask()
        self.calendar.add_todo.side_effect = PutError('403 Forbidden')

        self.backend.launch_setting_thread()
        self.assertIn(task.id, self.backend.to_set,
                      'a refused push must stay queued for a retry')

        self.backend.do_periodic_import()
        self.assertIn(task.id, self.ds.tasks.lookup,
                      'a task the server never confirmed must not be '
                      'deleted by the import')
        self.assertIn(task.id, self.backend.to_set)

        # the server accepts it later: it gets created and keeps living
        self.calendar.add_todo.side_effect = self._server_accepts
        self.backend.launch_setting_thread()
        self.assertNotIn(task.id, self.backend.to_set)
        self.assertEqual(self.calendar.add_todo.call_count, 2)
        self.backend.do_periodic_import()
        self.assertIn(task.id, self.ds.tasks.lookup)

    def test_task_created_during_the_fetch_is_kept(self):
        created = []

        def fetch_while_user_types(**kw):
            result = list(self.server)
            created.append(self._new_subtask('typed during the fetch'))
            return result

        self.calendar.todos.side_effect = fetch_while_user_types
        self.backend.do_periodic_import()
        task = created[0]
        self.assertIn(task.id, self.ds.tasks.lookup)
        self.assertIn(task.id, self.backend.to_set)

        self.calendar.todos.side_effect = lambda **kw: list(self.server)
        self.backend.launch_setting_thread()
        self.assertEqual(self.calendar.add_todo.call_count, 1)

    def test_task_created_during_the_first_import_is_kept(self):
        # GTG restarts: the root and an old subtask predate the session,
        # the old subtask is no longer on the server
        old = self.ds.tasks.new('deleted by another client meanwhile',
                                parent=self.root.id)
        self.backend = self._make_backend(self.ds)
        created = []

        def fetch_while_user_types(**kw):
            result = list(self.server)
            created.append(self._new_subtask('typed during the fetch'))
            return result

        self.calendar.todos.side_effect = fetch_while_user_types
        self.backend.do_periodic_import()
        task = created[0]
        self.assertIn(task.id, self.ds.tasks.lookup,
                      'a task created during this session must not be '
                      'deleted by the first import')
        self.assertIn(task.id, self.backend.to_set)
        self.assertNotIn(old.id, self.ds.tasks.lookup,
                         'a task that predates the session and is gone '
                         'from the server is still deleted')

    def test_import_relaunches_a_stopped_drain(self):
        task = self._new_subtask()
        self.calendar.add_todo.side_effect = PutError('403 Forbidden')
        self.backend.launch_setting_thread()  # fails, drain stops
        self.assertIn(task.id, self.backend.to_set)
        with patch.object(Backend, _MANGLED_LAUNCH) as launch:
            self.backend.do_periodic_import()
        launch.assert_called_with()

    def test_permanent_refusal_gives_up_without_deleting(self):
        task = self._new_subtask()
        self.calendar.add_todo.side_effect = PutError('403 Forbidden')
        signals = BackendSignals()
        with patch.object(signals, 'backend_failed') as failed:
            for _ in range(MAX_SYNC_ATTEMPTS):
                self.backend.launch_setting_thread()
        failed.assert_called_once_with(self.backend.get_id(),
                                       BackendSignals.ERRNO_NETWORK)
        self.assertNotIn(task.id, self.backend.to_set)
        self.assertEqual(self.calendar.add_todo.call_count,
                         MAX_SYNC_ATTEMPTS)
        # the next import keeps it and queues one more attempt
        self.backend.do_periodic_import()
        self.assertIn(task.id, self.ds.tasks.lookup)
        self.assertIn(task.id, self.backend.to_set)

    def test_created_todo_records_its_server_identity(self):
        task = self._new_subtask()
        self.backend.launch_setting_thread()
        namespace = self.backend.namespace
        self.assertEqual(task.get_attribute(REMOTE_UID_ATTR, namespace),
                         str(task.id))
        self.assertEqual(task.get_attribute('url', namespace),
                         CAL_URL + str(task.id) + '.ics')
        self.assertEqual(task.get_attribute('calendar_url', namespace),
                         CAL_URL)

    def test_task_deleted_on_the_server_is_still_deleted(self):
        task = self._new_subtask()
        self.backend.launch_setting_thread()
        self.backend.do_periodic_import()
        self.assertIn(task.id, self.ds.tasks.lookup)

        # another client deletes it on the server
        self.server[:] = [self.root_todo]
        self.backend.do_periodic_import()
        self.assertNotIn(task.id, self.ds.tasks.lookup)
        self.assertNotIn(task.id, self.backend.to_set)

    def test_imported_todo_deleted_on_the_server_is_still_deleted(self):
        self.server[:] = []
        self.backend.do_periodic_import()
        self.assertNotIn(self.root.id, self.ds.tasks.lookup)


@patch('GTG.backends.backend_caldav.is_connection_up', new=lambda: True)
@patch('GTG.backends.generic_backend.is_connection_up', new=lambda: True)
@patch.object(Backend, _MANGLED_LAUNCH, new=lambda self: None)
class PartialFirstImportTest(TestCase):
    """A first import can fail partway on an account with several
    calendars. A task it fetched before failing was on the server: if
    another client deletes it before the next import, it must be deleted
    locally, not pushed back as a task created in this session."""

    def test_task_fetched_by_a_failed_first_import_is_not_pushed_back(self):
        first, second = Mock(), Mock()
        first.name, first.url = 'my calendar', CAL_URL
        second.name, second.url = 'second', 'https://my.fa.ke/cal2/'
        todo = Mock()
        todo.instance.vtodo = vobject.readOne(VTODO_ROOT)
        todo.parent = first
        todo.url = CAL_URL + ROOT_UID + '.ics'
        server = [todo]
        first.todos.side_effect = lambda **kw: list(server)
        first.todo_by_uid.side_effect = NotFoundError
        second.todos.side_effect = requests.exceptions.ConnectionError('down')
        with patch('GTG.backends.backend_caldav.caldav.DAVClient') as dav:
            dav.return_value.principal.return_value.calendars\
                .return_value = [first, second]
            backend = Backend({
                'pid': 'test', 'service-url': 'unittest', 'username': 'u',
                'password': 'p', 'period': 1, 'is-first-run': False})
            backend.register_datastore(Datastore())
            backend.initialize()
        backend.do_periodic_import()  # the second calendar fails
        tid = uid_to_task_id(ROOT_UID)
        self.assertIn(tid, backend.datastore.tasks.lookup)

        server.clear()  # deleted by another client
        second.todos.side_effect = lambda **kw: []
        backend.do_periodic_import()
        self.assertNotIn(tid, backend.datastore.tasks.lookup)
        self.assertNotIn(tid, backend.to_set)
