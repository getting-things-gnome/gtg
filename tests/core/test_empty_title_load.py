# -----------------------------------------------------------------------------
# Getting Things GNOME! - a personal organizer for the GNOME desktop
# -----------------------------------------------------------------------------

"""Regression tests for tasks with an empty title.

A CalDAV VTODO without SUMMARY (SUMMARY is optional in RFC 5545) became
a task with an empty title. It was saved as <title/>, and the loader
asserted on the missing text, so GTG refused to start.
"""

from uuid import uuid4

from lxml.etree import fromstring

from GTG.core.tasks import Task, TaskStore


def roundtrip(store: TaskStore) -> TaskStore:
    new_store = TaskStore()
    new_store.from_xml(store.to_xml(), None)
    return new_store


def test_new_task_with_empty_title_gets_fallback():
    task = Task(id=uuid4(), title='')
    assert task.title == '(no title)'


def test_new_task_with_blank_title_gets_fallback():
    task = Task(id=uuid4(), title='\n\t')
    assert task.title == '(no title)'


def test_blank_title_survives_roundtrip():
    store = TaskStore()
    store.new('\n')
    loaded = roundtrip(store)
    assert len(loaded.data) == 1
    assert loaded.data[0].title == '(no title)'


def test_existing_file_with_empty_title_element_loads():
    tid = str(uuid4())
    xml = fromstring(
        '<tasklist>'
        f'<task id="{tid}" status="Active">'
        '<title/>'
        '<tags/>'
        '<dates><added>2026-01-01T00:00:00</added>'
        '<modified>2026-01-01T00:00:00</modified></dates>'
        '<subtasks/>'
        '<content><![CDATA[]]></content>'
        '</task>'
        '</tasklist>'
    )
    store = TaskStore()
    store.from_xml(xml, None)
    assert len(store.data) == 1
    assert store.data[0].title == '(no title)'
