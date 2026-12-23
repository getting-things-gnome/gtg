# -----------------------------------------------------------------------------
# Getting Things GNOME! - a personal organizer for the GNOME desktop
# -----------------------------------------------------------------------------

"""Translatable strings must be formatted after the translation lookup.

_("{0} (Open)".format(tags)) looks up the already formatted text, which
no catalog contains, so it is never translated. The right form is
_("{0} (Open)").format(tags). This scans GTG's sources for the wrong
form: % formatting, str.format() or an f-string inside the call.
"""

import ast
from pathlib import Path
from unittest import TestCase

GETTEXT_NAMES = {'_', 'gettext', 'ngettext', 'pgettext', 'N_', 'C_'}
SOURCES = Path(__file__).resolve().parents[2] / 'GTG'


def formatted_before_lookup(path):
    source = path.read_text(encoding='utf-8')
    try:
        tree = ast.parse(source)
    except SyntaxError:
        # Newer syntax than the running Python understands, such as the
        # match statement on Python 3.9: that file cannot be checked here.
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, 'id', getattr(node.func, 'attr', None))
        if name not in GETTEXT_NAMES:
            continue
        for arg in node.args[:2]:
            if (isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.Mod)) \
                    or isinstance(arg, ast.JoinedStr) \
                    or (isinstance(arg, ast.Call)
                        and getattr(arg.func, 'attr', None) == 'format'):
                yield f'{path.relative_to(SOURCES.parent)}:{node.lineno}'
                break


class FormatOrderTest(TestCase):

    def test_translatable_strings_are_formatted_after_lookup(self):
        files = list(SOURCES.rglob('*.py.in')) + [
            # skip files generated from a .py.in template
            path for path in SOURCES.rglob('*.py')
            if not path.with_name(path.name + '.in').exists()]
        offenders = [hit for path in files
                     for hit in formatted_before_lookup(path)]
        self.assertEqual(offenders, [])
