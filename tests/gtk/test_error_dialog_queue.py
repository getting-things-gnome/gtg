# -----------------------------------------------------------------------------
# Getting Things GNOME! - a personal organizer for the GNOME desktop
# -----------------------------------------------------------------------------

"""Two errors in a row must not freeze GTG.

When a second error happened while the first error dialog was open,
closing the first dialog took the second one out of the queue as well.
Closing the second dialog then called Queue.get() on an empty queue,
which blocked the main thread forever. The dialog class is replaced by
a mock: these tests need no display.
"""

import threading
from unittest import TestCase
from unittest.mock import Mock, patch

from GTG.gtk import errorhandler


CONTINUE = errorhandler.ExceptionHandlerDialog.Response.CONTINUE


class ErrorDialogQueueTest(TestCase):

    def setUp(self):
        while not errorhandler.exception_dialog_queue.empty():
            errorhandler.exception_dialog_queue.get_nowait()
        # Collect the dialogs as they are created: on master,
        # do_error_dialog() does not return them (#1397)
        self.dialogs = []

        def new_dialog(*args, **kwargs):
            dialog = Mock(ignorable=True)
            self.dialogs.append(dialog)
            return dialog

        patcher = patch('GTG.gtk.errorhandler.ExceptionHandlerDialog',
                        side_effect=new_dialog)
        dialog_class = patcher.start()
        dialog_class.Response = errorhandler.ExceptionHandlerDialog.Response
        self.addCleanup(patcher.stop)

    def tearDown(self):
        while not errorhandler.exception_dialog_queue.empty():
            errorhandler.exception_dialog_queue.get_nowait()

    def respond(self, dialog):
        """Call handle_response, failing instead of hanging if it blocks."""
        worker = threading.Thread(target=errorhandler.handle_response,
                                  args=(dialog, CONTINUE), daemon=True)
        worker.start()
        worker.join(2)
        self.assertFalse(worker.is_alive(),
                         'handle_response blocked: the GUI would freeze')

    def test_closing_two_dialogs_in_a_row_does_not_block(self):
        errorhandler.do_error_dialog(ValueError('one'))
        errorhandler.do_error_dialog(ValueError('two'))
        first, second = self.dialogs
        first.show.assert_called_once()
        second.show.assert_not_called()

        self.respond(first)
        second.show.assert_called_once()

        self.respond(second)
        self.assertTrue(errorhandler.exception_dialog_queue.empty())

    def test_queued_dialogs_are_shown_one_at_a_time(self):
        for n in range(3):
            errorhandler.do_error_dialog(ValueError(str(n)))
        dialogs = self.dialogs

        self.respond(dialogs[0])
        dialogs[1].show.assert_called_once()
        dialogs[2].show.assert_not_called()

        self.respond(dialogs[1])
        dialogs[2].show.assert_called_once()

        self.respond(dialogs[2])
        self.assertTrue(errorhandler.exception_dialog_queue.empty())
