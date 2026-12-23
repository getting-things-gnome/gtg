# -----------------------------------------------------------------------------
# Getting Things GNOME! - a personal organizer for the GNOME desktop
# -----------------------------------------------------------------------------

"""Regression tests for unreadable dates in the data file (#940).

A single date that cannot be parsed used to raise ValueError in
TaskStore.from_xml and abort the loading of the whole file, so GTG
could not start. The loader now drops that date with a warning and
keeps loading.
"""

from GTG.core.tasks import TaskStore, Status
from GTG.core.dates import Date


def load_with(field: str, value: str, status: Status = Status.ACTIVE):
    """Save two tasks with valid dates, break one date of the first
    task in the XML, and load the result in a fresh store."""
    store = TaskStore()
    broken = store.new('broken')
    healthy = store.new('healthy')
    for task in (broken, healthy):
        task.date_due = Date('2026-03-01')
        task.date_start = Date('2026-02-01')
    if status is not Status.ACTIVE:
        broken.status = status
        broken.is_active = False
        broken.date_closed = Date('2026-01-15')

    xml = store.to_xml()
    task_element = next(t for t in xml.iter('task')
                        if t.findtext('title') == 'broken')
    task_element.find('dates').find(field).text = value

    loaded = TaskStore()
    loaded.from_xml(xml, None)
    by_title = {t.title: t for t in loaded.lookup.values()}
    return by_title, broken


def test_invalid_due_date_does_not_abort_loading():
    tasks, _ = load_with('due', 'not-a-date')
    assert set(tasks) == {'broken', 'healthy'}
    assert not tasks['broken'].date_due
    assert tasks['broken'].date_start == Date('2026-02-01')
    assert tasks['healthy'].date_due == Date('2026-03-01')


def test_invalid_start_date_does_not_abort_loading():
    tasks, _ = load_with('start', 'not-a-date')
    assert set(tasks) == {'broken', 'healthy'}
    assert not tasks['broken'].date_start
    assert tasks['broken'].date_due == Date('2026-03-01')
    assert tasks['healthy'].date_start == Date('2026-02-01')


def test_invalid_closed_date_falls_back_on_modification_date():
    tasks, broken = load_with('done', 'not-a-date', Status.DONE)
    assert set(tasks) == {'broken', 'healthy'}
    assert tasks['broken'].date_closed == Date(
        str(broken.date_modified)[:10])
