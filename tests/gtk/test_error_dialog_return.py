# -----------------------------------------------------------------------------
# Getting Things GNOME! - a personal organizer for the GNOME desktop
# -----------------------------------------------------------------------------

"""do_error_dialog must return the dialog it shows (#940).

The startup, activation and opening error paths of the application
call dialog.set_application() on the returned dialog. do_error_dialog
returned None, so these paths raised AttributeError and the user saw
no error dialog at all. The dialog class is replaced by a mock: these
tests need no display.
"""

from unittest import TestCase, skipIf
from unittest.mock import Mock, patch

from GTG.gtk import errorhandler

try:
    from GTG.gtk.application import Application
except SyntaxError:
    # GTG.gtk.action_row uses a match statement, which needs Python
    # 3.10, while CI runs Python 3.9.
    Application = None


class ErrorDialogReturnTest(TestCase):

    def setUp(self):
        # do_error_dialog queues every dialog it creates: start empty
        while not errorhandler.exception_dialog_queue.empty():
            errorhandler.exception_dialog_queue.get_nowait()

    def tearDown(self):
        while not errorhandler.exception_dialog_queue.empty():
            errorhandler.exception_dialog_queue.get_nowait()

    @patch('GTG.gtk.errorhandler.ExceptionHandlerDialog')
    def test_do_error_dialog_returns_the_dialog(self, dialog_class):
        dialog = errorhandler.do_error_dialog(
            ValueError('boom'), 'Startup', ignorable=False)
        self.assertIs(dialog, dialog_class.return_value)

    @skipIf(Application is None, 'GTG.gtk.application needs Python 3.10')
    @patch('GTG.gtk.application.GLib')
    @patch('GTG.gtk.errorhandler.ExceptionHandlerDialog')
    def test_startup_error_dialog_is_attached_to_the_app(self, dialog_class,
                                                         glib):
        app = Mock(_exception=ValueError('boom'),
                   _exception_dialog_timeout_id=42)
        self.assertTrue(Application._check_exception(app))
        dialog_class.return_value.set_application.assert_called_once_with(app)
