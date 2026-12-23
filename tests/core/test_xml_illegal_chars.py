# -----------------------------------------------------------------------------
# Getting Things GNOME! - a personal organizer for the GNOME desktop
# -----------------------------------------------------------------------------

"""Regression tests for characters that XML 1.0 cannot hold.

A control character in a title or description (a form feed pasted from
a document, an ESC in a CalDAV SUMMARY) made lxml raise ValueError on
every save, so nothing could be written any more.
"""

import os
import shutil
import tempfile

from lxml import etree

from GTG.core.datastore import Datastore
from GTG.core.saved_searches import SavedSearchStore
from GTG.core.tags import TagStore
from GTG.core.tasks import TaskStore


BAD = 'a\x00b\x08c\x0bd\x0ce\x1bf\ufffeg\uffffh'
CLEAN = 'abcdefgh'


def reparse(element):
    return etree.fromstring(etree.tostring(element))


def test_task_title_with_control_chars_is_saved_without_them():
    store = TaskStore()
    store.new(BAD)
    loaded = TaskStore()
    loaded.from_xml(reparse(store.to_xml()), None)
    assert loaded.data[0].title == CLEAN


def test_task_content_with_control_chars_is_saved_without_them():
    store = TaskStore()
    task = store.new('title')
    task.content = 'line1\n\tline2\x1b' + BAD
    loaded = TaskStore()
    loaded.from_xml(reparse(store.to_xml()), None)
    assert loaded.data[0].content == 'line1\n\tline2' + CLEAN


def test_tag_name_and_attributes_with_control_chars():
    store = TagStore()
    tag = store.new(BAD)
    tag.color = 'ff00ff\x0c'
    tag.icon = 'face\x1b'
    root = reparse(store.to_xml())
    element = root.find(TagStore.XML_TAG)
    assert element.get('name') == CLEAN
    assert element.get('color') == 'ff00ff'
    assert element.get('icon') == 'face'


def test_saved_search_with_control_chars():
    store = SavedSearchStore()
    store.new(BAD, '@tag\x0c')
    root = reparse(store.to_xml())
    element = root.find(SavedSearchStore.XML_TAG)
    assert element.get('name') == CLEAN
    assert element.get('query') == '@tag'


def test_datastore_save_keeps_main_file():
    root = tempfile.mkdtemp()
    try:
        path = os.path.join(root, 'gtg_data.xml')
        ds = Datastore()
        ds.tasks.new('pasted\x0cpage break')
        ds.save(path)
        assert os.path.isfile(path)
        assert not os.path.exists(path + '__')
        etree.parse(path)
    finally:
        shutil.rmtree(root)
