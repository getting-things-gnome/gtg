"""A parent's DESCRIPTION must follow changes of its subtasks.

GTG pushes a plain-text projection of the task content as DESCRIPTION,
where each subtask reference becomes a '[ ] title' or '[x] title' line.
When only the subtask was pushed after it was renamed, marked done or
deleted, the parent's server text kept the old lines, and the next import
of the parent (after a restart or a remote edit) replaced its rich
content with that stale text."""
from unittest import TestCase
from unittest.mock import patch

import vobject
from caldav.lib.error import NotFoundError
from GTG.backends import generic_backend
from GTG.backends.backend_caldav import Backend
from GTG.core.datastore import Datastore
from GTG.core.tasks import Status


class FakeServerTodo:
    """The parts of caldav's Todo the backend uses, server side state
    included: save() stores the serialized data, bumping SEQUENCE."""

    def __init__(self, calendar, ical):
        self.parent = calendar
        self.instance = vobject.readOne(ical)
        self.url = f'{calendar.url}{self.instance.vtodo.uid.value}.ics'

    def save(self, increase_seqno=True):
        vtodo = self.instance.vtodo
        if vtodo.uid.value in self.parent.failing:
            raise RuntimeError('server unreachable')
        if increase_seqno and 'sequence' in vtodo.contents:
            vtodo.sequence.value = str(int(vtodo.sequence.value) + 1)
        self.parent.stored[vtodo.uid.value] = self.instance.serialize()
        return self

    def delete(self):
        self.parent.stored.pop(self.instance.vtodo.uid.value)


class FakeCalendar:
    """A calendar whose todos() returns fresh copies of what was last
    stored, as a real server does on every fetch."""

    def __init__(self, name='gtg', url='https://my.fa.ke/gtg/'):
        self.name, self.url, self.stored = name, url, {}
        self.failing = set()

    def todos(self, include_completed=False, sort_keys=()):
        return [FakeServerTodo(self, ical) for ical in self.stored.values()]

    def add_todo(self, ical):
        return FakeServerTodo(self, ical).save()

    def todo_by_uid(self, uid):
        if uid not in self.stored:
            raise NotFoundError(uid)
        return FakeServerTodo(self, self.stored[uid])

    def server_vtodo(self, uid):
        return vobject.readOne(self.stored[uid]).vtodo

    def description(self, uid):
        vtodo = self.server_vtodo(uid)
        return vtodo.description.value if 'description' in vtodo.contents \
            else ''


def vcalendar(uid, summary, extra=''):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//other//EN\r\n"
            f"BEGIN:VTODO\r\nUID:{uid}\r\nDTSTAMP:20261201T100000Z\r\n"
            "CREATED:20261201T100000Z\r\nLAST-MODIFIED:20261201T100000Z\r\n"
            f"SUMMARY:{summary}\r\nSEQUENCE:0\r\n{extra}"
            "END:VTODO\r\nEND:VCALENDAR\r\n")


class _InertTimer:
    """Stands for threading.Timer: the tests drain the queue themselves."""

    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        pass

    def cancel(self):
        pass


@patch.object(generic_backend.threading, 'Timer', _InertTimer)
@patch('GTG.backends.backend_caldav.is_connection_up', new=lambda: True)
class ParentProjectionTest(TestCase):

    @staticmethod
    @patch('GTG.backends.periodic_import_backend.threading.Timer')
    @patch('GTG.backends.backend_caldav.caldav.DAVClient')
    def _setup_backend(calendar, dav_client, timer):
        datastore = Datastore()
        parameters = {'pid': 'favorite', 'service-url': 'color',
                      'username': 'blue', 'password': 'no red', 'period': 1,
                      'is-first-run': False}
        backend = Backend(parameters)
        # an account set up by 0.7, whose untagged tasks go to its
        # default calendar
        backend.set_parameter('default-calendar', calendar.name)
        backend.register_datastore(datastore)
        dav_client.return_value.principal.return_value.calendars\
            .return_value = [calendar]
        backend.initialize()
        backend.do_periodic_import()
        return datastore, backend

    def setUp(self):
        """A parent with one subtask, both on the server, whose rich
        content references the subtask and was pushed."""
        self.calendar = FakeCalendar()
        self.calendar.add_todo(vcalendar('p-1', 'Parent'))
        self.calendar.add_todo(vcalendar(
            'c-1', 'Child', 'RELATED-TO;RELTYPE=PARENT:p-1\r\n'))
        self.datastore, self.backend = self._setup_backend(self.calendar)
        self.parent = next(t for t in self.datastore.tasks.lookup.values()
                           if t.title == 'Parent')
        self.child = self.parent.children[0]
        self.parent.content = f"Notes\n{{! {self.child.id} !}}\n"
        self.backend.set_task(self.parent)
        self.assertEqual('Notes\n[ ] Child', self.calendar.description('p-1'))

    def parent_sequence(self):
        return int(self.calendar.server_vtodo('p-1').sequence.value)

    def test_marking_subtask_done_updates_parent_description(self):
        self.child.set_status(Status.DONE)
        self.backend.set_task(self.child)
        self.assertEqual('COMPLETED',
                         self.calendar.server_vtodo('c-1').status.value)
        self.assertEqual('Notes\n[x] Child', self.calendar.description('p-1'))

    def test_renaming_subtask_updates_parent_description(self):
        self.child.title = 'Renamed child'
        self.backend.set_task(self.child)
        self.assertEqual('Notes\n[ ] Renamed child',
                         self.calendar.description('p-1'))

    def test_deleting_subtask_updates_parent_description(self):
        self.datastore.tasks.remove(self.child.id)
        self.backend.remove_task(self.child.id)
        self.assertNotIn('c-1', self.calendar.stored)
        self.assertEqual('Notes', self.calendar.description('p-1'))

    def test_new_subtask_updates_parent_description(self):
        new = self.datastore.tasks.new('Second child', parent=self.parent.id)
        self.parent.content += f"{{! {new.id} !}}\n"
        self.backend.set_task(new)
        self.assertEqual('Notes\n[ ] Child\n[ ] Second child',
                         self.calendar.description('p-1'))

    def test_moved_subtask_updates_old_parent_description(self):
        self.calendar.add_todo(vcalendar('p-2', 'Other parent'))
        self.backend.do_periodic_import()
        other = next(t for t in self.datastore.tasks.lookup.values()
                     if t.title == 'Other parent')
        # the import above may have re-applied the parent's own push
        self.parent.content = f"Notes\n{{! {self.child.id} !}}\n"
        self.datastore.tasks.unparent(self.child.id)  # drops the reference
        self.datastore.tasks.parent(self.child.id, other.id)
        self.child.title = 'Moved child'
        self.backend.set_task(self.child)
        self.assertEqual('Notes', self.calendar.description('p-1'))

    def test_parent_not_pushed_when_its_description_is_unchanged(self):
        sequence = self.parent_sequence()
        self.child.add_tag(self.datastore.tags.new('errand'))
        self.backend.set_task(self.child)
        self.assertEqual(sequence, self.parent_sequence())

    def test_parent_not_on_the_server_is_not_created(self):
        local_parent = self.datastore.tasks.new('Local only parent')
        child = self.datastore.tasks.new('Synced child',
                                         parent=local_parent.id)
        self.backend.set_task(child)
        self.assertIn(str(child.id), self.calendar.stored)
        self.assertNotIn(str(local_parent.id), self.calendar.stored)

    def test_remote_subtask_deletion_updates_parent_description(self):
        """Another client deleted the subtask: the import removes it
        locally, and the surviving parent must follow on the server."""
        self.calendar.stored.pop('c-1')
        self.backend.do_periodic_import()
        self.assertNotIn(self.child.id, self.datastore.tasks.lookup)
        self.assertEqual([self.parent.id], list(self.backend.to_set))
        # the import above may have re-applied the parent's own push
        self.parent.content = f"Notes\n{{! {self.child.id} !}}\n"
        self.backend.launch_setting_thread()
        self.assertEqual('Notes', self.calendar.description('p-1'))

    def test_remote_subtask_deletion_does_not_create_a_local_parent(self):
        """A subtask moved under a parent that was never on the server,
        then deleted by another client: the parent must not be created on
        the server."""
        local_parent = self.datastore.tasks.new('Local only parent')
        self.datastore.tasks.unparent(self.child.id)
        self.datastore.tasks.parent(self.child.id, local_parent.id)
        self.calendar.stored.pop('c-1')
        self.backend.do_periodic_import()
        self.assertNotIn(local_parent.id, self.backend.to_set)
        self.backend.launch_setting_thread()
        self.assertNotIn(str(local_parent.id), self.calendar.stored)

    def test_failing_parent_push_is_queued_not_charged_to_the_child(self):
        self.calendar.failing.add('p-1')
        self.child.title = 'Renamed child'
        self.backend.set_task(self.child)  # must not raise
        self.assertEqual('Renamed child',
                         self.calendar.server_vtodo('c-1').summary.value)
        self.assertEqual([self.parent.id], list(self.backend.to_set))
