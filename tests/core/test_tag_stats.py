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


"""TagStats coalesces recalculation requests with a flag that is cleared
once the idle callback has run. If the recalculation raises, the flag must
be cleared all the same, or every later request is ignored and the counts
shown in the sidebar stay frozen until the next restart."""

from unittest import TestCase
from unittest.mock import patch

from gi.repository import GLib

from GTG.core.datastore import Datastore


class TagStatsRecalculationTest(TestCase):

    def setUp(self):
        self.ds = Datastore()
        self.run_pending_callbacks()

    def run_pending_callbacks(self):
        context = GLib.MainContext.default()
        while context.pending():
            context.iteration(False)

    def open_count(self):
        return self.ds.get_task_counts_by_handle('all').task_count_open

    def test_counts_still_update_after_a_failed_recalculation(self):
        # GLib reports the exception of an idle callback through
        # sys.excepthook: capture it there to keep the output clean.
        with (patch.object(self.ds.tag_stats, 'recalculate_all',
                           side_effect=RuntimeError('boom')) as recalculate,
              patch('sys.excepthook') as excepthook):
            self.ds.tasks.new('first')
            self.run_pending_callbacks()
        recalculate.assert_called_once()
        # The error must still be reported, not swallowed.
        excepthook.assert_called_once()

        self.ds.tasks.new('second')
        self.run_pending_callbacks()

        self.assertEqual(self.open_count(), 2)

    def test_several_changes_trigger_a_single_recalculation(self):
        with patch.object(self.ds.tag_stats,
                          'recalculate_all') as recalculate:
            self.ds.tasks.new('first')
            self.ds.tasks.new('second')
            self.run_pending_callbacks()
        recalculate.assert_called_once()
