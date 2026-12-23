"""A sync round trip must not flatten the content of a task.

GTG pushes a plain-text projection of the task content as DESCRIPTION:
the tag line is dropped and each subtask reference ({! id !}) becomes a
'[ ] title' line. When GTG re-imported its own push (an echo), it used
to write that projection back over the rich local content. The echo was
re-imported after every local edit or creation because the caldav
library bumps SEQUENCE once more on save, on top of GTG's own bump."""
from datetime import timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

import vobject
from GTG.backends.backend_caldav import SEQUENCE, Backend, Translator
from GTG.core.datastore import Datastore


class FakeServerTodo:
    """The parts of caldav's Todo the backend uses, server side state
    included: save() stores the serialized data, and bumps SEQUENCE
    when it is present unless increase_seqno=False, like
    CalendarObjectResource.save() in caldav 1.x and 3.x. caldav 2.0 to
    2.2 accept increase_seqno but always bump: see always_bump."""

    def __init__(self, calendar, ical):
        self.parent = calendar
        self.instance = vobject.readOne(ical)
        self.url = f'{calendar.url}{self.instance.vtodo.uid.value}.ics'

    def save(self, increase_seqno=True):
        vtodo = self.instance.vtodo
        bump = increase_seqno or self.parent.always_bump
        if bump and 'sequence' in vtodo.contents:
            vtodo.sequence.value = str(int(vtodo.sequence.value) + 1)
        self.parent.stored[vtodo.uid.value] = self.instance.serialize()
        return self

    def delete(self):
        self.parent.stored.pop(self.instance.vtodo.uid.value)


class FakeCalendar:
    """A calendar whose todos() returns fresh copies of what was last
    stored, as a real server does on every fetch."""

    def __init__(self, name='gtg', url='https://my.fa.ke/gtg/',
                 always_bump=False):
        self.name, self.url, self.stored = name, url, {}
        self.always_bump = always_bump

    def todos(self, include_completed=False, sort_keys=()):
        return [FakeServerTodo(self, ical) for ical in self.stored.values()]

    def add_todo(self, ical):
        # caldav's add_todo() goes through save() with its default,
        # increase_seqno=True
        return FakeServerTodo(self, ical).save()

    def todo_by_uid(self, uid):
        return FakeServerTodo(self, self.stored[uid])

    def server_vtodo(self, uid):
        return vobject.readOne(self.stored[uid]).vtodo


def vcalendar(uid, summary, extra=''):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//other//EN\r\n"
            f"BEGIN:VTODO\r\nUID:{uid}\r\nDTSTAMP:20261201T100000Z\r\n"
            "CREATED:20261201T100000Z\r\nLAST-MODIFIED:20261201T100000Z\r\n"
            f"SUMMARY:{summary}\r\n{extra}END:VTODO\r\nEND:VCALENDAR\r\n")


@patch('GTG.backends.backend_caldav.is_connection_up', new=lambda: True)
class ContentEchoTest(TestCase):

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

    def _imported_parent(self, always_bump=False):
        calendar = FakeCalendar(always_bump=always_bump)
        calendar.add_todo(vcalendar('p-1', 'Parent', 'SEQUENCE:0\r\n'))
        calendar.add_todo(vcalendar(
            'c-1', 'Child', 'SEQUENCE:0\r\nRELATED-TO;RELTYPE=PARENT:p-1\r\n'))
        datastore, backend = self._setup_backend(calendar)
        parent = next(t for t in datastore.tasks.lookup.values()
                      if t.title == 'Parent')
        return calendar, datastore, backend, parent

    def test_local_edit_survives_its_own_echo(self):
        calendar, datastore, backend, parent = self._imported_parent()
        child = parent.children[0]
        parent.add_tag(datastore.tags.new('work'))
        parent.content = f"@work\n\nCall Bob about the **budget**\n" \
                         f"{{! {child.id} !}}\n"
        content = parent.content
        backend.set_task(parent)
        self.assertEqual(SEQUENCE.get_gtg(parent, backend.namespace),
                         int(calendar.server_vtodo('p-1').sequence.value),
                         'the server holds a SEQUENCE GTG does not know')
        backend.do_periodic_import()
        self.assertEqual(content, parent.content)

    def test_local_edit_survives_its_echo_with_caldav_2(self):
        """caldav 2.0 to 2.2 bump SEQUENCE even with increase_seqno=False:
        GTG must read the stored value back, not assume it."""
        calendar, datastore, backend, parent = self._imported_parent(
            always_bump=True)
        child = parent.children[0]
        parent.add_tag(datastore.tags.new('work'))
        parent.content = f"@work\n\nCall Bob\n{{! {child.id} !}}\n"
        content = parent.content
        backend.set_task(parent)
        self.assertEqual(SEQUENCE.get_gtg(parent, backend.namespace),
                         int(calendar.server_vtodo('p-1').sequence.value),
                         'the server holds a SEQUENCE GTG does not know')
        backend.do_periodic_import()
        self.assertEqual(content, parent.content)

    def test_created_task_survives_its_own_echo(self):
        calendar = FakeCalendar()
        datastore, backend = self._setup_backend(calendar)
        parent = datastore.tasks.new('Plan trip')
        parent.add_tag(datastore.tags.new('travel'))
        child = datastore.tasks.new('Book train', parent=parent.id)
        parent.content = f"@travel\n\nThings to do\n{{! {child.id} !}}\n"
        content = parent.content
        backend.set_task(child)
        backend.set_task(parent)
        self.assertEqual(
            SEQUENCE.get_gtg(parent, backend.namespace),
            int(calendar.server_vtodo(str(parent.id)).sequence.value),
            'the server holds a SEQUENCE GTG does not know')
        backend.do_periodic_import()
        self.assertEqual(content, parent.content)

    def test_remote_edit_of_another_field_keeps_rich_content(self):
        calendar, datastore, backend, parent = self._imported_parent()
        child = parent.children[0]
        parent.add_tag(datastore.tags.new('work'))
        parent.content = f"@work\n\nBuy **milk**\n{{! {child.id} !}}\nend"
        content = parent.content
        backend.set_task(parent)
        # another client renames the todo and bumps SEQUENCE, leaving
        # GTG's DESCRIPTION and its hash parameter untouched
        todo = calendar.todo_by_uid('p-1')
        todo.instance.vtodo.summary.value = 'Parent renamed elsewhere'
        todo.save()
        backend.do_periodic_import()
        self.assertEqual('Parent renamed elsewhere', parent.title)
        self.assertEqual(content, parent.content)

    def test_remote_description_edit_is_still_imported(self):
        calendar, datastore, backend, parent = self._imported_parent()
        parent.content = 'original text'
        backend.set_task(parent)
        # another client edits DESCRIPTION but keeps GTG's now stale
        # hash parameter, as clients preserving unknown params do
        todo = calendar.todo_by_uid('p-1')
        todo.instance.vtodo.description.value = 'edited in another client'
        todo.save()
        backend.do_periodic_import()
        self.assertEqual('edited in another client', parent.content)

    def test_synced_task_is_not_pushed_again_east_of_utc(self):
        """A task created in GTG has a date-only added date, written as
        CREATED at local midnight in UTC, i.e. the previous day east of
        UTC. Once the echo is no longer re-imported, that CREATED value
        must not count as a local change, or every flush pushes the
        todo again."""
        east = timezone(timedelta(hours=2))
        with patch('GTG.core.dates.LOCAL_TIMEZONE', east), \
                patch('GTG.backends.backend_caldav.LOCAL_TIMEZONE', east):
            calendar = FakeCalendar()
            datastore, backend = self._setup_backend(calendar)
            task = datastore.tasks.new('Created in GTG')
            backend.set_task(task)
            backend.do_periodic_import()
            todo = backend._cache.get_todo(str(task.id))
            self.assertFalse(
                Translator.should_sync(task, backend.namespace, todo),
                [f.dav_name for f in Translator.changed_attrs(
                    task, backend.namespace, todo)])
            stored = calendar.stored[str(task.id)]
            backend.set_task(task)
            self.assertEqual(stored, calendar.stored[str(task.id)],
                             'a flush with no change pushed the todo again')
