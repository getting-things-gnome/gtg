# -----------------------------------------------------------------------------
# Getting Things GNOME! - a personal organizer for the GNOME desktop
# Copyright (c) The GTG Team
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

"""The <recurring> element must survive loading and saving.

0.6 wrote it for every task, and the 0.7 store neither read nor wrote it:
every repeating task lost its recurrence at the first save after the
upgrade, and a recurrence set in 0.7 was gone after a restart.
"""

import datetime
from unittest import TestCase
from uuid import UUID

from lxml.etree import XML

from GTG.core.dates import Date
from GTG.core.tags import TagStore
from GTG.core.tasks import TaskStore

PARENT = '0b0e7e2c-4c1a-4f55-9a7e-3d2a1b6c0001'
CHILD = '0b0e7e2c-4c1a-4f55-9a7e-3d2a1b6c0002'


def task_xml(tid, recurring, subtasks='', due='2026-07-17'):
    return (f'<task id="{tid}" status="Active">'
            '<title>t</title><tags/>'
            '<dates><added>2026-07-01</added>'
            '<modified>2026-07-11 10:20:30.123456</modified>'
            f'<due>{due}</due></dates>'
            f'{recurring}'
            f'<subtasks>{subtasks}</subtasks>'
            '<content/></task>')


def load(*tasks):
    store = TaskStore()
    store.from_xml(XML('<tasklist>' + ''.join(tasks) + '</tasklist>'),
                   TagStore())
    return store


def reload(store):
    return load_root(store.to_xml())


def load_root(root):
    store = TaskStore()
    store.from_xml(root, TagStore())
    return store


class TestRecurrenceLoading(TestCase):

    def test_06_recurring_task_keeps_its_recurrence(self):
        store = load(task_xml(PARENT,
                              '<recurring enabled="true"><term>Friday</term>'
                              '<updated_date>2026-07-11 10:20:30.123456'
                              '</updated_date></recurring>'))
        task = next(iter(store.lookup.values()))
        self.assertTrue(task.is_recurring)
        self.assertEqual('Friday', task.recurring_term)
        self.assertEqual(datetime.datetime(2026, 7, 11, 10, 20, 30, 123456),
                         task.recurring_updated_date)
        # loading restores the state, it must not compute a new due date
        self.assertEqual(Date('2026-07-17'), task.date_due)

    def test_06_iso_t_separator_update_date_loads(self):
        # 0.6 also writes the update date with a 'T' separator
        store = load(task_xml(PARENT,
                              '<recurring enabled="true"><term>day</term>'
                              '<updated_date>2026-07-11T10:20:30.123456'
                              '</updated_date></recurring>'))
        task = next(iter(store.lookup.values()))
        self.assertEqual(datetime.datetime(2026, 7, 11, 10, 20, 30, 123456),
                         task.recurring_updated_date)

    def test_non_recurring_task_stays_plain(self):
        store = load(task_xml(PARENT,
                              '<recurring enabled="false"><term>None</term>'
                              '<updated_date>9999-12-30</updated_date>'
                              '</recurring>'))
        task = next(iter(store.lookup.values()))
        self.assertFalse(task.is_recurring)
        self.assertIsNone(task.recurring_term)
        # the 0.6 placeholder date is not a real update date
        self.assertNotEqual(9999, task.recurring_updated_date.year)

    def test_disabled_recurrence_keeps_its_term(self):
        # 0.6 kept the term of a recurrence switched off, so switching it
        # back on offers the same period
        store = load(task_xml(PARENT,
                              '<recurring enabled="false"><term>week</term>'
                              '</recurring>'))
        task = next(iter(store.lookup.values()))
        self.assertFalse(task.is_recurring)
        self.assertEqual('week', task.recurring_term)

    def test_unknown_term_is_ignored_without_failing(self):
        store = load(task_xml(PARENT,
                              '<recurring enabled="true"><term>bogus</term>'
                              '</recurring>'))
        task = next(iter(store.lookup.values()))
        self.assertFalse(task.is_recurring)
        self.assertIsNone(task.recurring_term)

    def test_task_without_recurring_element_loads(self):
        store = load(task_xml(PARENT, ''))
        self.assertFalse(next(iter(store.lookup.values())).is_recurring)

    def test_loading_does_not_touch_subtask_due_dates(self):
        store = load(
            task_xml(PARENT,
                     '<recurring enabled="true"><term>day</term></recurring>',
                     subtasks=f'<sub>{CHILD}</sub>'),
            task_xml(CHILD,
                     '<recurring enabled="true"><term>day</term></recurring>',
                     due='2026-07-20'))
        child = store.lookup[UUID(CHILD)]
        self.assertTrue(child.is_recurring)
        self.assertEqual(Date('2026-07-20'), child.date_due)


class TestRecurrenceSaving(TestCase):

    def test_recurrence_survives_a_save_and_reload(self):
        store = load(task_xml(PARENT,
                              '<recurring enabled="true"><term>5</term>'
                              '<updated_date>2026-07-11 10:20:30.123456'
                              '</updated_date></recurring>'))
        task = next(iter(reload(store).lookup.values()))
        self.assertTrue(task.is_recurring)
        self.assertEqual('5', task.recurring_term)
        self.assertEqual(datetime.datetime(2026, 7, 11, 10, 20, 30, 123456),
                         task.recurring_updated_date)
        self.assertEqual(Date('2026-07-17'), task.date_due)

    def test_recurrence_set_in_07_survives_a_restart(self):
        store = load(task_xml(PARENT, ''))
        task = next(iter(store.lookup.values()))
        task.set_recurring(True, 'month')
        again = next(iter(reload(store).lookup.values()))
        self.assertTrue(again.is_recurring)
        self.assertEqual('month', again.recurring_term)

    def test_saved_element_has_the_06_layout(self):
        # same layout as 0.6, so a file saved by 0.7 still opens in 0.6
        store = load(task_xml(PARENT,
                              '<recurring enabled="true"><term>Monday</term>'
                              '</recurring>'))
        element = store.to_xml().find('task/recurring')
        self.assertIsNotNone(element)
        self.assertEqual('true', element.get('enabled'))
        self.assertEqual('Monday', element.findtext('term'))
        self.assertIsNotNone(element.find('updated_date'))
