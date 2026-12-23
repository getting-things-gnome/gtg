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

"""GTG must start when the Settings portal cannot be used.

The color scheme is read from the XDG Settings portal. Without a
running xdg-desktop-portal, or with a backend that lacks the setting,
the read raises GLib.Error and the startup failed with the error
dialog. With libportal older than 0.8, Portal has no get_settings()
and the application could not even be created. In all these cases GTG
must fall back on its own dark mode preference. The portal is mocked:
these tests need neither a portal nor a display.
"""

from unittest import TestCase, skipIf
from unittest.mock import Mock, patch

from gi.repository import GLib

try:
    from GTG.gtk import application
except SyntaxError:
    # GTG.gtk.action_row uses a match statement, which needs Python
    # 3.10, while CI runs Python 3.9.
    application = None

NO_APP = 'GTG.gtk.application needs Python 3.10'


def _portal_error():
    return GLib.Error('org.freedesktop.portal.Desktop was not provided')


@skipIf(application is None, NO_APP)
class PortalWithoutSettingsTest(TestCase):

    @patch('GTG.gtk.application.Xdp')
    def test_libportal_without_get_settings(self, xdp):
        # libportal < 0.8: Portal exists but has no get_settings()
        xdp.Portal.initable_new.return_value = Mock(spec=[])
        app = application.Application('org.gnome.GTG.PortalTest')
        self.assertIsNone(app.portal)

    @patch('GTG.gtk.application.Xdp')
    def test_portal_creation_error(self, xdp):
        xdp.Portal.initable_new.side_effect = _portal_error()
        app = application.Application('org.gnome.GTG.PortalTest')
        self.assertIsNone(app.portal)


@skipIf(application is None, NO_APP)
class StartupColorSchemeTest(TestCase):

    def _startup(self, read_string):
        app = Mock()
        app._exception = None
        app.settings.read_string = read_string
        portal_at_preferences = []

        def preferences(the_app):
            portal_at_preferences.append(bool(the_app.portal))
            return Mock()

        backends = Mock()
        backends.return_value.get_saved_backends_list.return_value = []
        config_core = Mock()
        config_core.get_subconfig.return_value.get.return_value = True
        with patch.multiple('GTG.gtk.application',
                            Gtk=Mock(), BackendFactory=backends,
                            CoreConfig=Mock(return_value=config_core),
                            clipboard=Mock(), Timer=Mock(),
                            PluginsDialog=Mock(),
                            Preferences=Mock(side_effect=preferences)):
            application.Application.do_startup(app)
        return app, portal_at_preferences

    def test_unreadable_portal_falls_back_on_preference(self):
        app, portal_at_preferences = self._startup(
            Mock(side_effect=_portal_error()))
        self.assertIsNone(app._exception)
        app.toggle_darkmode.assert_called_once_with(True)
        self.assertFalse(app.portal)
        # The preferences then offer the manual dark mode switch
        self.assertEqual([False], portal_at_preferences)

    def test_readable_portal_is_followed(self):
        app, portal_at_preferences = self._startup(
            Mock(return_value='default'))
        self.assertIsNone(app._exception)
        app.toggle_darkmode.assert_called_once_with(False)
        app.settings.connect.assert_called_once_with(
            'changed', app.update_theme)
        self.assertEqual([True], portal_at_preferences)

    def test_update_theme_survives_unreadable_portal(self):
        app = Mock()
        app.settings.read_string.side_effect = _portal_error()
        application.Application.update_theme(
            app, None, 'org.gnome.desktop.interface', 'color-scheme', None)
        app.toggle_darkmode.assert_not_called()
