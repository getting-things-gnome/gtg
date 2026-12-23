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

"""An unexpected error in one periodic import must not end syncing.

It used to leave running_iteration set, so every later timer tick and
'Synchronize now' only queued an urgent run that never came, and
backend_sync_ended was never emitted (the sync spinner kept spinning).
"""

from unittest import TestCase
from unittest.mock import patch

from GTG.backends.generic_backend import GenericBackend
from GTG.backends.periodic_import_backend import PeriodicImportBackend


class _FlakyBackend(PeriodicImportBackend):
    _general_description = {
        GenericBackend.BACKEND_NAME: 'flaky',
        GenericBackend.BACKEND_TYPE: GenericBackend.TYPE_READWRITE,
    }

    def __init__(self, parameters):
        super().__init__(parameters)
        self.import_timer = None
        self.calls = 0

    def do_periodic_import(self):
        self.calls += 1
        if self.calls == 1:
            raise KeyError('unexpected')


@patch('GTG.backends.periodic_import_backend.BackendSignals')
class PeriodicImportAfterErrorTest(TestCase):

    def setUp(self):
        # A long period: the timer must not fire on its own during the test.
        self.backend = _FlakyBackend({'pid': 'flaky', 'period': 60,
                                      'enabled': True})

    def tearDown(self):
        if self.backend.import_timer:
            self.backend.import_timer.cancel()

    def _fail_once(self, signals):
        with self.assertLogs('GTG.backends.periodic_import_backend',
                             level='ERROR') as logs:
            self.backend.start_get_tasks()
        self.assertIn('KeyError', '\n'.join(logs.output))
        self.assertEqual(self.backend.calls, 1)
        self.assertFalse(self.backend.running_iteration)
        signals().backend_sync_ended.assert_called_with(
            self.backend.get_id())

    def test_next_timer_tick_imports_again(self, signals):
        self._fail_once(signals)
        timer = self.backend.import_timer
        self.assertIsNotNone(timer, 'no next periodic import scheduled')
        timer.cancel()
        timer.function()  # what the timer does when it fires
        self.assertEqual(self.backend.calls, 2)

    def test_sync_now_imports_again(self, signals):
        self._fail_once(signals)
        self.backend.start_get_tasks()  # what Datastore.sync_now() calls
        self.assertEqual(self.backend.calls, 2)
        self.assertFalse(self.backend.running_iteration)
