# -----------------------------------------------------------------------------
# Getting Things GNOME! - a personal organizer for the GNOME desktop
# -----------------------------------------------------------------------------

"""The activation and opening error dialogs must show the caught error.

do_activate and do_open passed self._exception to the error dialog.
That attribute only holds startup errors and is None at that point, so
the dialog did not get the exception that had just been caught. The
dialog function is replaced by a mock: these tests need no display.
"""

from unittest import TestCase, skipIf
from unittest.mock import Mock, patch

try:
    from GTG.gtk.application import Application
except SyntaxError:
    # GTG.gtk.action_row uses a match statement, which needs Python
    # 3.10, while CI runs Python 3.9.
    Application = None


@skipIf(Application is None, 'GTG.gtk.application needs Python 3.10')
class CaughtExceptionDialogTest(TestCase):

    def _failing_app(self, error):
        app = Mock(_exception=None)
        app._check_exception.return_value = False
        app.init_shared.side_effect = error
        return app

    @patch('GTG.gtk.application.do_error_dialog')
    def test_activation_dialog_gets_the_caught_error(self, error_dialog):
        error = RuntimeError('activation failed')
        Application.do_activate(self._failing_app(error))
        error_dialog.assert_called_once()
        self.assertIs(error_dialog.call_args.args[0], error)

    @patch('GTG.gtk.application.do_error_dialog')
    def test_opening_dialog_gets_the_caught_error(self, error_dialog):
        error = RuntimeError('opening failed')
        Application.do_open(self._failing_app(error), [], 0, '')
        error_dialog.assert_called_once()
        self.assertIs(error_dialog.call_args.args[0], error)
