from unittest import TestCase
from uuid import UUID

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('GtkSource', '5')

from GTG.core.tasks import id_to_uuid
from GTG.gtk.editor.taskview import subtask_reference_id


class SubtaskReferenceTest(TestCase):
    """0.6 wrote '{! id !}' lines with the raw task id, and a task imported
    from CalDAV had the server UID as id, which is not always a UUID.
    Parsing it with UUID() raised ValueError and the editor never opened."""

    def test_uuid_reference(self):
        tid = '1d34df07-4185-43ad-adbd-698a86193411'
        self.assertEqual(UUID(tid), subtask_reference_id('{! ' + tid + ' !}'))

    def test_non_uuid_reference_maps_like_the_loader(self):
        self.assertEqual(id_to_uuid('perso-1a'),
                         subtask_reference_id('{! perso-1a !}'))

    def test_indented_reference(self):
        self.assertEqual(id_to_uuid('perso-1a'),
                         subtask_reference_id('  {! perso-1a !}'))
