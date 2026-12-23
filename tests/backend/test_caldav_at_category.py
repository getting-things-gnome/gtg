"""A server category starting with '@' must not flap on import (#1305).

The tag store strips one leading '@' from tag names (it is GTG's tag
sigil), so the category '@1-Urgent' becomes the tag '1-Urgent'. The
import compared the raw remote names with the local tag names, so every
other import removed the tag and the next one added it back."""
from unittest import TestCase
from unittest.mock import Mock

import vobject
from GTG.backends.backend_caldav import Translator
from GTG.core.datastore import Datastore

NAMESPACE = 'unittest'
VTODO = ("BEGIN:VTODO\r\n"
         "CATEGORIES:{categories}\r\n"
         "CREATED:20201212T092155Z\r\n"
         "DTSTAMP:20201212T172830Z\r\n"
         "LAST-MODIFIED:20201212T172558Z\r\n"
         "SEQUENCE:1\r\n"
         "STATUS:NEEDS-ACTION\r\n"
         "SUMMARY:urgent thing\r\n"
         "UID:at-category@example.org\r\n"
         "END:VTODO\r\n")


class AtCategoryImportTest(TestCase):

    @staticmethod
    def _todo(categories='@1-Urgent,plain'):
        todo = Mock()
        todo.instance.vtodo = vobject.readOne(
            VTODO.format(categories=categories))
        todo.parent.name = 'My Calendar'
        return todo

    def _tag_names(self, task):
        return sorted(tag.name for tag in task.tags)

    def test_at_category_is_stable_across_imports(self):
        datastore = Datastore()
        task = datastore.tasks.new('urgent thing')
        expected = ['1-Urgent', 'DAV_My_Calendar', 'plain']
        for import_no in range(3):
            Translator.fill_task(self._todo(), task, NAMESPACE, datastore)
            self.assertEqual(expected, self._tag_names(task),
                             f'tags changed at import {import_no}')

    def test_at_category_tag_is_not_dropped_from_the_next_push(self):
        datastore = Datastore()
        task = datastore.tasks.new('urgent thing')
        for __ in range(2):
            Translator.fill_task(self._todo(), task, NAMESPACE, datastore)
        vcal = Translator.fill_vtodo(task, 'My Calendar', NAMESPACE)
        pushed = [value for prop in vcal.vtodo.contents['categories']
                  for value in prop.value]
        # the leading '@' itself is still not written back (#1305)
        self.assertEqual(['1-Urgent', 'plain'], sorted(pushed))

    def test_double_at_category_is_stable_across_imports(self):
        # the store strips one '@' only: '@@x' is the tag '@x'
        datastore = Datastore()
        task = datastore.tasks.new('urgent thing')
        for import_no in range(3):
            Translator.fill_task(self._todo('@@x'), task, NAMESPACE,
                                 datastore)
            self.assertEqual(['@x', 'DAV_My_Calendar'],
                             self._tag_names(task),
                             f'tags changed at import {import_no}')

    def test_bare_at_category_makes_no_empty_tag(self):
        datastore = Datastore()
        task = datastore.tasks.new('urgent thing')
        Translator.fill_task(self._todo('@,plain'), task, NAMESPACE,
                             datastore)
        self.assertEqual(['DAV_My_Calendar', 'plain'], self._tag_names(task))
