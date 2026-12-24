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

"""Deletions done by the CalDAV import must be safe.

When a todo is gone from the server, the import removes the matching
task locally. That removal used to:
- raise KeyError when a parent and its subtask were both gone (the
  parent's removal already cascaded to the subtask), aborting the
  import of the calendar;
- echo back through the datastore 'removed' signal as a local deletion
  to push, deleting live todos on the server (a todo moved to another
  calendar by another client, a subtask left behind by a client that
  deleted only its parent);
- cascade to subtasks that are still on the server.
A deletion made by the user in GTG must still reach the server.
"""

from unittest import TestCase
from unittest.mock import patch

import caldav
from caldav import Todo  # caldav.objects is gone in caldav 3

from GTG.backends import backend_caldav, generic_backend
from GTG.backends.backend_caldav import Backend, uid_to_task_id
from GTG.core.datastore import Datastore


class _InertTimer:
    """Stands for threading.Timer: every import cycle and every drain
    of the push queues is an explicit call in these tests."""

    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        pass

    def cancel(self):
        pass


class FakeCalendar:
    """A server calendar holding real caldav Todo objects."""

    def __init__(self, name):
        self.name = name
        self.url = caldav.lib.url.URL.objectify(f'http://fake/{name}/')
        self.client = None
        self.items = {}

    def todos(self, include_completed=False, sort_keys=()):
        return [todo for todo in self.items.values()
                if include_completed
                or todo.instance.vtodo.status.value != 'COMPLETED']

    def todo_by_uid(self, uid):
        try:
            return self.items[uid]
        except KeyError:
            raise caldav.lib.error.NotFoundError(uid) from None

    def put(self, uid, summary, parent=None, data=None,
            status='NEEDS-ACTION'):
        if data is None:
            lines = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//t//EN',
                     'BEGIN:VTODO', f'UID:{uid}', f'SUMMARY:{summary}',
                     'DTSTAMP:20261201T100000Z',
                     'CREATED:20261201T100000Z',
                     'LAST-MODIFIED:20261201T100000Z',
                     f'STATUS:{status}', 'SEQUENCE:0']
            if parent:
                lines.append(f'RELATED-TO;RELTYPE=PARENT:{parent}')
            lines += ['END:VTODO', 'END:VCALENDAR']
            data = '\r\n'.join(lines) + '\r\n'
        self.items[uid] = Todo(client=None, data=data, parent=self,
                               url=f'{self.url}{uid}.ics')

    def raw(self, uid):
        return self.items[uid].data


class _Principal:
    def __init__(self, calendars):
        self._calendars = calendars

    def calendars(self):
        return self._calendars


def _fake_delete(todo):
    """Todo.delete on the fake server."""
    todo.parent.items.pop(str(todo.instance.vtodo.uid.value), None)


@patch.object(generic_backend.threading, 'Timer', _InertTimer)
@patch('GTG.backends.periodic_import_backend.threading.Timer', _InertTimer)
@patch.object(Todo, 'delete', _fake_delete)
@patch.object(backend_caldav, 'is_connection_up', lambda: True)
class ImportDeletionsTest(TestCase):

    def _backend(self, *calendars):
        """A backend wired to a real Datastore, registered as an enabled
        backend so the datastore 'removed' signal reaches it, first
        import done."""
        self.ds = Datastore()
        backend = Backend({'pid': 'test', 'service-url': 'http://fake/',
                           'username': 'u', 'password': 'p', 'period': 15,
                           'is-first-run': True, 'enabled': True})
        backend.register_datastore(self.ds)
        principal = _Principal(list(calendars))
        backend._dav_client = type(
            'Client', (), {'principal': lambda self: principal})()
        self.ds.backends[backend.get_id()] = backend
        backend._do_periodic_import()
        backend._parameters['is-first-run'] = False
        backend.to_set.clear()
        backend.to_remove.clear()
        return backend

    def _titles(self):
        return sorted(t.title for t in self.ds.tasks.lookup.values())

    def _drain(self, backend):
        """Push the local changes GTG queued, as the setting thread
        would."""
        backend.launch_setting_thread()

    # -- parent and subtask both gone from the server --

    def _both_gone(self, plan_order):
        cal = FakeCalendar('gtg')
        cal.put('P', 'parent')
        cal.put('C', 'child', parent='P')
        cal.put('O', 'other')
        backend = self._backend(cal)
        self.assertIsNotNone(
            self.ds.tasks.lookup[uid_to_task_id('C')].parent)
        del cal.items['P']
        del cal.items['C']
        # The plan is built by iterating a set, so its order varies from
        # run to run: apply each order explicitly.
        plan = [('delete', str(uid_to_task_id(uid))) for uid in plan_order]
        counts = dict.fromkeys(('created', 'updated', 'unchanged',
                                'deleted', 'failed'), 0)
        backend._apply_calendar_import(cal.todos(), plan, counts)  # no raise
        self.assertEqual(counts['deleted'], 2)
        self.assertEqual(self._titles(), ['other'])
        self._drain(backend)
        self.assertEqual(sorted(cal.items), ['O'])

    def test_parent_then_child_both_gone(self):
        self._both_gone(['P', 'C'])

    def test_child_then_parent_both_gone(self):
        self._both_gone(['C', 'P'])

    # -- todo moved to another calendar by another client --

    def test_todo_moved_to_another_calendar_survives(self):
        cal_a, cal_b = FakeCalendar('A'), FakeCalendar('B')
        cal_a.put('MV', 'moving task')
        cal_a.put('STAY', 'stays in A')
        backend = self._backend(cal_a, cal_b)
        raw = cal_a.raw('MV')
        del cal_a.items['MV']
        cal_b.put('MV', None, data=raw)
        backend._do_periodic_import()
        self._drain(backend)
        self.assertEqual(sorted(cal_a.items), ['STAY'])
        self.assertEqual(sorted(cal_b.items), ['MV'],
                         'the moved todo must not be deleted from the '
                         'calendar it was moved to')
        backend._do_periodic_import()
        self.assertEqual(self._titles(), ['moving task', 'stays in A'])

    # -- another client deletes only the parent --

    def test_subtask_left_behind_by_a_parent_deletion_survives(self):
        cal = FakeCalendar('gtg')
        cal.put('P', 'parent')
        cal.put('C', 'child', parent='P')
        cal.put('O', 'other')
        backend = self._backend(cal)
        child_before = self.ds.tasks.lookup[uid_to_task_id('C')]
        del cal.items['P']
        backend._do_periodic_import()
        child = self.ds.tasks.lookup.get(uid_to_task_id('C'))
        self.assertIsNotNone(child, 'the subtask is still on the server')
        self.assertIsNone(child.parent)
        self.assertIs(child, child_before,
                      'the subtask must be detached, not removed and '
                      're-created (local state would be lost)')
        self._drain(backend)
        self.assertEqual(sorted(cal.items), ['C', 'O'],
                         'the subtask must not be deleted on the server')
        backend._do_periodic_import()
        self.assertEqual(self._titles(), ['child', 'other'])

    def test_completed_subtask_left_behind_survives(self):
        # later imports do not fetch completed todos: a completed
        # subtask missing from the fetch is still on the server
        cal = FakeCalendar('gtg')
        cal.put('P', 'parent')
        cal.put('C', 'done child', parent='P', status='COMPLETED')
        backend = self._backend(cal)
        child_before = self.ds.tasks.lookup[uid_to_task_id('C')]
        self.assertIsNotNone(child_before.parent)
        del cal.items['P']
        backend._do_periodic_import()
        child = self.ds.tasks.lookup.get(uid_to_task_id('C'))
        self.assertIs(child, child_before,
                      'a completed subtask still on the server must not '
                      'be removed locally')
        self.assertIsNone(child.parent)
        self._drain(backend)
        self.assertEqual(sorted(cal.items), ['C'])

    # -- a deletion made by the user in GTG still reaches the server --

    def test_user_deletion_still_reaches_the_server(self):
        cal = FakeCalendar('gtg')
        cal.put('P', 'parent')
        cal.put('C', 'child', parent='P')
        cal.put('O', 'other')
        backend = self._backend(cal)
        self.ds.tasks.remove(uid_to_task_id('P'))
        self._drain(backend)
        self.assertEqual(sorted(cal.items), ['O'])

    def test_user_deletion_after_an_import_deletion(self):
        # a task the import removed and re-created (moved between
        # calendars) can still be deleted by the user afterwards
        cal_a, cal_b = FakeCalendar('A'), FakeCalendar('B')
        cal_a.put('MV', 'moving task')
        backend = self._backend(cal_a, cal_b)
        raw = cal_a.raw('MV')
        del cal_a.items['MV']
        cal_b.put('MV', None, data=raw)
        backend._do_periodic_import()
        self._drain(backend)
        self.ds.tasks.remove(uid_to_task_id('MV'))
        self._drain(backend)
        self.assertEqual(sorted(cal_b.items), [])

    def test_user_deletion_right_after_a_move(self):
        # the user deletes the task before the setting thread has
        # handled the echo of the import's removal
        cal_a, cal_b = FakeCalendar('A'), FakeCalendar('B')
        cal_a.put('MV', 'moving task')
        backend = self._backend(cal_a, cal_b)
        raw = cal_a.raw('MV')
        del cal_a.items['MV']
        cal_b.put('MV', None, data=raw)
        backend._do_periodic_import()
        self.assertIn(uid_to_task_id('MV'), self.ds.tasks.lookup)
        self.ds.tasks.remove(uid_to_task_id('MV'))
        self._drain(backend)
        self.assertEqual(sorted(cal_b.items), [],
                         'the user deletion must reach the server')
