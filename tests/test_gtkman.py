#!/usr/bin/env python3
# vim:et:sta:sts=4:sw=4:ts=8:tw=79:
"""Tests for gtkman. They need a display, "make check" runs them using
xvfb-run. A fake man command and a temporary configuration file are used, so
the results don't depend on the system and user files are never touched."""

import configparser
import importlib.machinery
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ElementTree
from unittest import mock

SRC = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src')
SCRIPT = os.path.join(SRC, 'gtkman')
UI = os.path.join(SRC, 'gtkman.ui')

# Don't translate anything, so that messages can be compared
os.environ['LANGUAGE'] = 'C'
# Don't leave a __pycache__ directory in src
sys.dont_write_bytecode = True

# Prints its arguments and logs them, one line per call. Fails for pages
# named "missing".
FAKE_MAN = '''#!/bin/sh
if [ "$1" = "-w" ]; then
    echo "$FAKE_MANPATH"
    exit 0
fi
echo "$@" >> "$FAKE_MAN_LOG"
for i in "$@"; do
    [ "$i" = "missing" ] && exit 16
done
echo "page: $@"
'''


def load_script():
    loader = importlib.machinery.SourceFileLoader('gtkman', SCRIPT)
    spec = importlib.util.spec_from_loader('gtkman', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def setUpModule():
    global gtkman, Gtk
    # gtkman.ui is loaded from the current directory
    os.chdir(SRC)
    gtkman = load_script()
    Gtk = gtkman.Gtk
    if not Gtk.init_check()[0]:
        raise RuntimeError('No display found, use "make check"')


class GTKManTestCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.config_file = os.path.join(self.tmp, 'config', 'gtkman')
        self.man_log = os.path.join(self.tmp, 'man.log')
        self.bin = os.path.join(self.tmp, 'bin')
        os.mkdir(self.bin)
        self.add_command('man', FAKE_MAN)
        env = mock.patch.dict(os.environ, {
            'PATH': self.bin + ':' + os.environ['PATH'],
            'FAKE_MANPATH': '',
            'FAKE_MAN_LOG': self.man_log})
        env.start()
        self.addCleanup(env.stop)

    def add_command(self, name, content):
        path = os.path.join(self.bin, name)
        with open(path, 'w') as f:
            f.write(content)
        os.chmod(path, 0o755)

    def create_app(self, index=False):
        """Every app has its own configuration, as if it was running in a
        separate process. The index is not built, unless requested."""
        attributes = {'config': configparser.RawConfigParser(),
                      'config_file': self.config_file}
        if not index:
            attributes['manpagelists'] = lambda self: None
        app = type('App', (gtkman.GTKMan,), attributes)()
        self.addCleanup(self.destroy_app, app)
        return app

    def destroy_app(self, app):
        # Run anything that still needs the window
        while Gtk.events_pending():
            Gtk.main_iteration()
        with mock.patch.object(Gtk, 'main_quit'):
            app.window.destroy()

    def man_calls(self):
        if not os.path.exists(self.man_log):
            return []
        with open(self.man_log) as f:
            return f.read().splitlines()

    def text(self, app):
        start, end = app.textbuffer_manpage.get_bounds()
        return app.textbuffer_manpage.get_text(start, end, False)

    def wait_for(self, condition):
        end = time.monotonic() + 10
        while not condition():
            if time.monotonic() > end:
                self.fail('Timed out')
            while Gtk.events_pending():
                Gtk.main_iteration()
            time.sleep(0.01)


class ArgumentsTest(GTKManTestCase):

    def parse_invalid(self, *args):
        with mock.patch.object(gtkman, 'display_help') as display_help:
            with self.assertRaises(SystemExit) as e:
                gtkman.parse_args(list(args))
        display_help.assert_called_once_with()
        return e.exception.code

    def test_valid(self):
        self.assertEqual(gtkman.parse_args([]), (0, None))
        self.assertEqual(gtkman.parse_args(['ls']), (0, 'ls'))
        for section in range(10):
            self.assertEqual(
                gtkman.parse_args([str(section), 'ls']), (section, 'ls'))
        self.assertEqual(
            gtkman.parse_args(['n', 'array']), (gtkman.SECTION_N, 'array'))

    def test_invalid(self):
        for section in ('10', '-1', 'x', 'N', ''):
            with self.subTest(section=section):
                self.assertEqual(self.parse_invalid(section, 'ls'), 2)
        self.assertEqual(self.parse_invalid('1', 'ls', 'man'), 2)

    def run_script(self, *args, **env):
        environ = dict(os.environ, **env)
        environ.pop('DISPLAY', None)
        environ.pop('WAYLAND_DISPLAY', None)
        return subprocess.run(
            [sys.executable, SCRIPT] + list(args), env=environ, timeout=30,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def test_help_without_display(self):
        for option in ('-h', '--help'):
            result = self.run_script(option)
            self.assertEqual(result.returncode, 0)
            self.assertIn(b'--help', result.stdout)

    def test_locale_not_available(self):
        result = self.run_script('--help', LC_ALL='xx_XX.UTF-8')
        self.assertEqual(result.returncode, 0)
        self.assertIn(b'--help', result.stdout)


class IndexTest(GTKManTestCase):

    def create_pages(self, *pages):
        mandir = os.path.join(self.tmp, 'pages')
        for page in pages:
            path = os.path.join(mandir, page)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, 'w').close()
        return mandir

    def create_indexed_app(self, *dirs):
        os.environ['FAKE_MANPATH'] = ':'.join(dirs)
        app = self.create_app(index=True)
        self.wait_for(app.menuitem_index.get_sensitive)
        return app

    def rows(self, app, section=0):
        app.combobox_index_section.set_active(section)
        return [tuple(row)[:2] for row in app.liststore_index]

    def test_sections(self):
        pages = ['man%s/page%s.%s.gz' % (i, i, i) for i in '123456789n']
        app = self.create_indexed_app(self.create_pages(*pages))
        for section in range(1, 10):
            self.assertEqual(
                self.rows(app, section), [(section, 'page%d' % section)])
        self.assertEqual(
            self.rows(app, gtkman.SECTION_N), [(gtkman.SECTION_N, 'pagen')])
        self.assertEqual(len(self.rows(app)), 10)

    def test_any_section_has_no_duplicates(self):
        app = self.create_indexed_app(
            self.create_pages('man1/printf.1.gz', 'man3/printf.3.gz'))
        self.assertEqual(self.rows(app), [(0, 'printf')])

    def test_filter(self):
        app = self.create_indexed_app(self.create_pages(
            'man1/false.1', 'man1/ls.1', 'man1/lsattr.1', 'man3/Tools.3',
            'man3/printf.3'))

        def names(text, section=0):
            app.entry_index_filter.set_text(text)
            app.entry_index_filter.emit('search-changed')
            return [row[1] for row in self.rows(app, section)]

        # Names that start with the text go first
        self.assertEqual(names('ls'), ['ls', 'lsattr', 'Tools', 'false'])
        self.assertEqual(names(' LS '), ['ls', 'lsattr', 'Tools', 'false'])
        self.assertEqual(names('ls', 3), ['Tools'])
        self.assertEqual(names('nothing'), [])
        self.assertEqual(len(names('')), 5)

    def test_filter_is_applied_while_typing(self):
        app = self.create_indexed_app(
            self.create_pages('man1/ls.1', 'man1/printf.1'))
        app.entry_index_filter.set_text('ls')
        self.wait_for(lambda: len(app.liststore_index) == 1)
        # Typing in the list still searches the names
        self.assertEqual(app.treeview_index.get_search_column(), 1)

    def test_filter_enter_opens_page(self):
        app = self.create_indexed_app(
            self.create_pages('man1/false.1', 'man1/ls.1', 'man1/lsattr.1'))
        app.dialog_index.show()
        app.entry_index_filter.set_text('nothing')
        app.entry_index_filter.activate()
        self.assertTrue(app.dialog_index.get_visible())
        self.assertEqual(self.man_calls(), [])
        app.entry_index_filter.set_text('ls')
        app.entry_index_filter.activate()
        self.assertFalse(app.dialog_index.get_visible())
        app.treeview_index.get_selection().select_path(1)
        app.entry_index_filter.activate()
        self.assertEqual(self.man_calls(), ['-- ls', '-- lsattr'])

    def test_compression(self):
        app = self.create_indexed_app(self.create_pages(
            'man1/a.1', 'man1/b.1.gz', 'man1/c.1.xz', 'man1/d.1.bz2',
            'man1/e.1.Z', 'man1/f.1.zst', 'man1/g.1.lz', 'man1/h.1.lzma'))
        self.assertEqual([row[1] for row in self.rows(app, 1)],
                         list('abcdefgh'))

    def test_not_section_n(self):
        app = self.create_indexed_app(self.create_pages('mann/page.new'))
        self.assertEqual(self.rows(app), [])

    def test_missing_directory(self):
        app = self.create_indexed_app(
            '/nonexistent', self.create_pages('man1/ls.1'))
        self.assertEqual(self.rows(app), [(0, 'ls')])

    @unittest.skipIf(os.geteuid() == 0, 'root can read all directories')
    def test_unreadable_directory(self):
        unreadable = os.path.join(self.tmp, 'unreadable')
        os.mkdir(unreadable, 0o000)
        app = self.create_indexed_app(
            unreadable, self.create_pages('man1/ls.1'))
        self.assertEqual(self.rows(app), [(0, 'ls')])

    def test_man_not_installed(self):
        os.environ['PATH'] = '/nonexistent'
        app = self.create_app(index=True)
        self.wait_for(lambda: app.label_statusbar.get_text()
                      == 'ERROR: man command not found.')
        self.assertFalse(app.menuitem_index.get_sensitive())

    def test_created_in_main_thread(self):
        threads = []
        create_index = gtkman.GTKMan.create_index

        def wrapper(app):
            threads.append(threading.current_thread())
            create_index(app)

        with mock.patch.object(gtkman.GTKMan, 'create_index', wrapper):
            self.create_indexed_app(self.create_pages('man1/ls.1'))
        self.assertEqual(threads, [threading.main_thread()])


class OpenPageTest(GTKManTestCase):

    def test_manpage(self):
        app = self.create_app()
        self.assertEqual(app.manpage(0, 'ls'), 'page: -- ls\n')
        self.assertEqual(app.manpage(1, 'ls'), 'page: -- 1 ls\n')
        self.assertEqual(
            app.manpage(gtkman.SECTION_N, 'array'), 'page: -- n array\n')

    def test_page_not_found(self):
        self.assertEqual(self.create_app().manpage(0, 'missing'),
                         'No manual page found for "missing"')

    def test_name_is_not_an_option(self):
        self.create_app().manpage(0, '-w')
        self.assertEqual(self.man_calls(), ['-- -w'])

    def test_man_not_installed(self):
        app = self.create_app()
        os.environ['PATH'] = '/nonexistent'
        self.assertEqual(
            app.manpage(0, 'ls'), 'ERROR: man command not found.')

    def test_encoding(self):
        app = self.create_app()
        self.add_command('man', "#!/bin/sh\nprintf 'caf\\351'\n")
        for encoding, text in (('ISO-8859-1', 'caf\xe9'),
                               ('UTF-8', 'caf\ufffd')):
            with self.subTest(encoding=encoding), mock.patch.object(
                    gtkman.locale, 'getpreferredencoding',
                    return_value=encoding):
                self.assertEqual(app.manpage(0, 'page'), text)

    def test_open_page(self):
        app = self.create_app()
        app.open_page(1, 'ls')
        self.assertEqual(self.text(app), 'page: -- 1 ls\n')
        self.assertEqual(app.entry_search.get_text(), 'ls')
        self.assertEqual(app.combobox_section.get_active(), 1)
        self.assertEqual(self.man_calls(), ['-- 1 ls'])

    def test_search(self):
        app = self.create_app()
        app.entry_search.set_text(' ls; something')
        app.entry_search.activate()
        self.assertEqual(self.man_calls(), ['-- ls'])

    def test_changing_section_loads_page(self):
        app = self.create_app()
        app.open_page(1, 'printf')
        app.combobox_section.set_active(3)
        self.assertEqual(self.man_calls(), ['-- 1 printf', '-- 3 printf'])

    def test_open_from_index(self):
        app = self.create_app()
        app.liststore_index.append([1, 'ls'])
        app.liststore_index.append([3, 'printf'])
        selection = app.treeview_index.get_selection()
        app.dialog_index.show()

        # Nothing happens if no page is selected
        selection.unselect_all()
        app.button_index_open.clicked()
        self.assertTrue(app.dialog_index.get_visible())
        self.assertEqual(self.man_calls(), [])

        selection.select_path(0)
        app.button_index_open.clicked()
        self.assertFalse(app.dialog_index.get_visible())
        self.assertEqual(self.man_calls(), ['-- 1 ls'])

        selection.select_path(1)
        app.treeview_index.row_activated(
            Gtk.TreePath(1), app.treeview_index.get_column(0))
        self.assertEqual(self.man_calls(), ['-- 1 ls', '-- 3 printf'])

    def test_new_window_runs_same_script(self):
        app = self.create_app()
        with mock.patch.object(gtkman.subprocess, 'Popen') as popen:
            app.on_menuitem_new_activate(None)
            self.wait_for(lambda: popen.called)
        self.assertEqual(popen.call_args[0][0], [sys.executable, SCRIPT])


class FormattingTest(GTKManTestCase):

    def check(self, output, text, *spans):
        with self.subTest(output=output):
            self.assertEqual(
                gtkman.parse_formatting(output), (text, list(spans)))

    def test_plain(self):
        self.check('', '')
        self.check('a [1m b_\n\tc', 'a [1m b_\n\tc')

    def test_escape_sequences(self):
        self.check('\x1b[1mNAME\x1b[0m x', 'NAME x', ('bold', 0, 4))
        self.check('a \x1b[4mb\x1b[24m \x1b[3mc\x1b[23m', 'a b c',
                   ('underline', 2, 3), ('italic', 4, 5))
        self.check('\x1b[1ma\x1b[4mb\x1b[22mc\x1b[md', 'abcd',
                   ('bold', 0, 2), ('underline', 1, 3))
        self.check('\x1b[1;4mab\x1b[0m', 'ab',
                   ('bold', 0, 2), ('underline', 0, 2))
        # Not turned off
        self.check('a\x1b[1mb', 'ab', ('bold', 1, 2))
        # Nothing between them
        self.check('\x1b[1m\x1b[0ma', 'a')

    def test_other_sequences_are_removed(self):
        self.check('\x1b[38;5;1mred\x1b[0m\x1b[2K', 'red')
        self.check('\x1b]8;;man:ls(1)\x1b\\ls\x1b]8;;\x07', 'ls')
        self.check('a\x1b7b\x0c\x08c\x1b', 'abc')

    def test_overstrike(self):
        self.check('N\bNA\bA x', 'NA x', ('bold', 0, 2))
        self.check('_\ba_\bb', 'ab', ('underline', 0, 2))
        self.check('_\ba\ba', 'a', ('bold', 0, 1), ('underline', 0, 1))
        self.check('_\b_', '_', ('bold', 0, 1))
        self.check('+\bo', 'o')

    def test_shown_in_window(self):
        self.add_command('man', """#!/bin/sh
[ "$MAN_KEEP_FORMATTING" = 1 ] || exit 1
printf '\\303\\251 \\033[1mbold\\033[0m \\033[4mline\\033[0m'
""")
        app = self.create_app()
        with mock.patch.object(gtkman.locale, 'getpreferredencoding',
                               return_value='UTF-8'):
            app.open_page(1, 'page')
        self.assertEqual(self.text(app), '\xe9 bold line')

        def tagged(name):
            tag = app.textbuffer_manpage.get_tag_table().lookup(name)
            return ''.join(
                char for i, char in enumerate(self.text(app))
                if app.textbuffer_manpage.get_iter_at_offset(i).has_tag(tag))

        self.assertEqual(tagged('Mono'), '\xe9 bold line')
        self.assertEqual(tagged('Bold'), 'bold')
        self.assertEqual(tagged('Underline'), 'line')


class ReferencesTest(unittest.TestCase):

    def find(self, text, *pages):
        return [(text[start:end], section, page) for start, end, section, page
                in gtkman.find_references(
                    text, lambda section, page: (section, page) in pages)]

    def test_existing_pages(self):
        self.assertEqual(
            self.find('LS(1) see ls(1), (printf(3)) or foo(1), f(x), ls (1)',
                      (1, 'ls'), (3, 'printf')),
            [('ls(1)', 1, 'ls'), ('printf(3)', 3, 'printf')])

    def test_names(self):
        for text, section, page in (
                ('git-log(1)', 1, 'git-log'),
                ('git\u2010log(1)', 1, 'git-log'),
                ('File::Spec(3pm)', 3, 'File::Spec'),
                ('array(n)', gtkman.SECTION_N, 'array'),
                ('g++(1)', 1, 'g++'),
                ('ld.so(8)', 8, 'ld.so')):
            with self.subTest(text=text):
                self.assertEqual(self.find('a %s.' % text, (section, page)),
                                 [(text, section, page)])

    def test_part_of_name_is_not_a_reference(self):
        self.assertEqual(self.find('foo-ls(1) x.ls(1)', (1, 'ls')), [])

    def test_hyphenated(self):
        text = 'see wcr\u2010\n     tomb(3)'
        self.assertEqual(
            self.find(text, (3, 'wcrtomb')),
            [('wcr\u2010', 3, 'wcrtomb'), ('tomb(3)', 3, 'wcrtomb')])
        self.assertEqual(
            self.find('see git-\n  log(1)', (1, 'git-log')),
            [('git-', 1, 'git-log'), ('log(1)', 1, 'git-log')])
        self.assertEqual(
            self.find('well-\n  ls(1)', (1, 'ls')), [('ls(1)', 1, 'ls')])


class NavigationTest(GTKManTestCase):

    def setUp(self):
        super().setUp()
        self.app = self.create_app()
        self.app.page_names = [set() for i in range(10)]
        self.app.page_names[0] = {'ls', 'cp'}
        self.app.window.show()

    def add_pages(self, content):
        self.add_command('man', FAKE_MAN + content)

    def click(self, offset, button=1, state=0):
        view = self.app.textview_manpage
        while Gtk.events_pending():
            Gtk.main_iteration()
        rect = view.get_iter_location(
            self.app.textbuffer_manpage.get_iter_at_offset(offset))
        x, y = view.buffer_to_window_coords(
            Gtk.TextWindowType.TEXT, rect.x + rect.width // 2,
            rect.y + rect.height // 2)
        event = mock.Mock(
            x=x, y=y, button=button, state=gtkman.Gdk.ModifierType(state))
        self.app.on_textview_manpage_motion_notify_event(view, event)
        self.app.on_textview_manpage_button_release_event(view, event)

    def current(self):
        return (self.app.combobox_section.get_active(),
                self.app.entry_search.get_text())

    def buttons(self):
        return (self.app.toolbutton_back.get_sensitive(),
                self.app.toolbutton_forward.get_sensitive())

    def test_click(self):
        self.add_pages('echo "see cp(1) or mv(1)"\n')
        self.app.open_page(1, 'ls')
        text = self.text(self.app)
        # Not links
        self.click(text.index('see'))
        self.click(text.index('mv(1)'))
        self.click(text.index('cp(1)'), button=3)
        self.assertEqual(self.current(), (1, 'ls'))
        # Selecting text doesn't follow links
        textbuffer = self.app.textbuffer_manpage
        textbuffer.select_range(*textbuffer.get_bounds())
        self.click(text.index('cp(1)'))
        self.assertEqual(self.current(), (1, 'ls'))
        textbuffer.place_cursor(textbuffer.get_start_iter())
        self.click(text.index('cp(1)'))
        self.assertEqual(self.current(), (1, 'cp'))

    def test_click_opens_new_window(self):
        self.add_pages('echo "see cp(1) or array(n) or mv(1)"\n')
        self.app.page_names[gtkman.SECTION_N - 1] = {'array'}
        self.app.open_page(1, 'ls')
        text = self.text(self.app)
        control = gtkman.Gdk.ModifierType.CONTROL_MASK
        with mock.patch.object(gtkman.subprocess, 'Popen') as popen:
            # Not a link
            self.click(text.index('mv(1)'), button=2)
            for page, options, args in (
                    ('cp(1)', {'button': 2}, ['1', 'cp']),
                    ('cp(1)', {'state': control}, ['1', 'cp']),
                    ('array(n)', {'button': 2}, ['n', 'array'])):
                with self.subTest(page=page, options=options):
                    popen.reset_mock()
                    self.click(text.index(page), **options)
                    self.wait_for(lambda: popen.called)
                    popen.assert_called_once()
                    self.assertEqual(popen.call_args[0][0],
                                     [sys.executable, SCRIPT] + args)
        # The current page doesn't change
        self.assertEqual(self.current(), (1, 'ls'))
        self.assertEqual(self.buttons(), (False, False))

    def test_links_are_added_when_index_is_ready(self):
        mandir = os.path.join(self.tmp, 'pages')
        os.makedirs(os.path.join(mandir, 'man1'))
        open(os.path.join(mandir, 'man1', 'cp.1'), 'w').close()
        os.environ['FAKE_MANPATH'] = mandir
        self.add_pages('echo "see cp(1)"\n')
        app = self.create_app(index=True)
        app.open_page(1, 'ls')
        self.wait_for(lambda: app.links)
        self.assertEqual(app.links[0][2:], (1, 'cp'))

    def test_back_and_forward(self):
        app = self.app
        self.assertEqual(self.buttons(), (False, False))
        app.on_toolbutton_back_clicked(None)
        app.on_toolbutton_forward_clicked(None)
        for page in ('a', 'b', 'c'):
            app.open_page(1, page)
        self.assertEqual(self.buttons(), (True, False))
        app.toolbutton_back.emit('clicked')
        self.assertEqual(self.current(), (1, 'b'))
        self.assertEqual(self.text(app), 'page: -- 1 b\n')
        self.assertEqual(self.buttons(), (True, True))
        app.toolbutton_back.emit('clicked')
        self.assertEqual(self.current(), (1, 'a'))
        self.assertEqual(self.buttons(), (False, True))
        app.toolbutton_forward.emit('clicked')
        self.assertEqual(self.current(), (1, 'b'))
        # Opening another page drops the ones after the current
        app.open_page(3, 'd')
        self.assertEqual(self.buttons(), (True, False))
        app.toolbutton_back.emit('clicked')
        self.assertEqual(self.current(), (1, 'b'))

    def test_same_page_is_added_once(self):
        self.app.open_page(1, 'ls')
        self.app.entry_search.activate()
        self.assertEqual(self.buttons(), (False, False))
        self.app.combobox_section.set_active(2)
        self.app.toolbutton_back.emit('clicked')
        self.assertEqual(self.current(), (1, 'ls'))

    def test_scroll_position(self):
        self.add_pages('seq 1000\n')
        app = self.app
        app.open_page(1, 'a')
        position = self.text(app).index('\n500\n') + 1
        self.scroll(position)
        app.open_page(1, 'b')
        self.scroll()
        self.assertEqual(app.get_scroll_position(), 0)
        app.toolbutton_back.emit('clicked')
        self.scroll()
        self.assertEqual(app.get_scroll_position(), position)
        # Without waiting for the page to be scrolled
        app.toolbutton_forward.emit('clicked')
        app.toolbutton_back.emit('clicked')
        app.toolbutton_forward.emit('clicked')
        app.toolbutton_back.emit('clicked')
        self.scroll()
        self.assertEqual(app.get_scroll_position(), position)

    def scroll(self, position=None):
        if position is not None:
            self.app.set_scroll_position(position)
        self.wait_for(lambda: self.app.pending_scroll is None)


class FindTest(GTKManTestCase):

    def setUp(self):
        super().setUp()
        self.app = self.create_app()
        self.app.textbuffer_set_manpage('foo bar Foo baz bar foo')
        self.app.on_menuitem_find_activate(None)

    def find(self, text):
        self.app.entry_find.set_text(text)
        self.app.button_find.clicked()

    def place_cursor(self, position):
        textbuffer = self.app.textbuffer_manpage
        textbuffer.place_cursor(textbuffer.get_iter_at_offset(position))

    def assertSelected(self, start, end):
        bounds = self.app.textbuffer_manpage.get_selection_bounds()
        self.assertEqual([i.get_offset() for i in bounds], [start, end])

    def assertNotFoundShown(self, shown):
        self.assertEqual(self.app.label_find_notfound.get_visible(), shown)

    def test_next_and_previous(self):
        self.find('foo')
        self.assertSelected(0, 3)
        self.app.on_menuitem_findnext_activate(None)
        self.assertSelected(8, 11)
        self.app.on_menuitem_findnext_activate(None)
        self.assertSelected(20, 23)
        # There are no more matches
        self.app.on_menuitem_findnext_activate(None)
        self.assertSelected(20, 23)
        self.app.on_menuitem_findprev_activate(None)
        self.assertSelected(8, 11)
        self.app.on_menuitem_findprev_activate(None)
        self.assertSelected(0, 3)

    def test_after_moving_cursor(self):
        self.find('foo')
        self.place_cursor(4)
        self.app.on_menuitem_findnext_activate(None)
        self.assertSelected(8, 11)
        # The end of the text is closer than the length of the search text
        for position in (22, 23):
            self.place_cursor(position)
            self.app.on_menuitem_findprev_activate(None)
            self.assertSelected(20, 23)

    def test_match_case(self):
        self.app.switch_matchcase.set_active(True)
        self.find('Foo')
        self.assertSelected(8, 11)
        self.app.on_menuitem_find_activate(None)
        self.find('BAR')
        self.assertNotFoundShown(True)

    def test_found(self):
        self.find('bar')
        self.assertFalse(self.app.dialog_find.get_visible())
        self.assertNotFoundShown(False)
        self.assertTrue(self.app.menuitem_findnext.get_sensitive())
        self.assertTrue(self.app.menuitem_findprev.get_sensitive())

    def test_not_found(self):
        self.find('nothing')
        self.assertTrue(self.app.dialog_find.get_visible())
        self.assertNotFoundShown(True)
        self.assertFalse(self.app.menuitem_findnext.get_sensitive())
        self.assertFalse(self.app.menuitem_findprev.get_sensitive())

    def test_not_found_without_page(self):
        self.app.textbuffer_set_manpage('')
        self.find('foo')
        self.assertNotFoundShown(True)

    def test_not_found_is_cleared(self):
        self.find('nothing')
        self.app.entry_find.set_text('noth')
        self.assertNotFoundShown(False)
        self.find('nothing')
        self.app.switch_matchcase.set_active(True)
        self.assertNotFoundShown(False)
        self.find('nothing')
        self.app.on_button_findcancel_clicked(None)
        self.app.on_menuitem_find_activate(None)
        self.assertNotFoundShown(False)


class ConfigTest(GTKManTestCase):

    def write_config(self, content):
        os.makedirs(os.path.dirname(self.config_file), exist_ok=True)
        with open(self.config_file, 'wb') as f:
            f.write(content)

    def read_config(self):
        config = configparser.RawConfigParser()
        config.read(self.config_file)
        return {name: dict(config[name]) for name in config.sections()}

    def quit(self, app, width=0, height=0):
        app.win_width, app.win_height = width, height
        with mock.patch.object(Gtk, 'main_quit') as main_quit:
            app.gtk_main_quit(None)
        main_quit.assert_called_once_with()

    def set_width(self, app, width):
        app.on_menuitem_prefs_activate(None)
        app.spinbutton_width.set_value(width)
        app.button_prefs_ok.clicked()

    def test_defaults(self):
        app = self.create_app()
        app.on_menuitem_prefs_activate(None)
        self.assertEqual(app.spinbutton_width.get_value(), 80)
        self.assertEqual(os.environ['MANWIDTH'], '80')

    def test_saved_values_are_used(self):
        self.write_config(
            b'[Window]\nwidth = 900\nheight = 700\n[man]\nwidth = 100\n')
        app = self.create_app()
        app.on_menuitem_prefs_activate(None)
        self.assertEqual(app.spinbutton_width.get_value(), 100)
        self.assertEqual(os.environ['MANWIDTH'], '100')
        self.assertEqual(tuple(app.window.get_default_size()), (900, 700))

    def test_invalid_file(self):
        for content in (b'garbage\n', b'\xff\xfe\n',
                        b'[Window]\nwidth=a\nheight=5\n[man]\nwidth=b\n'):
            with self.subTest(content=content):
                self.write_config(content)
                app = self.create_app()
                self.assertEqual(os.environ['MANWIDTH'], '80')
                self.set_width(app, 90)
                self.assertEqual(self.read_config()['man'], {'width': '90'})

    def test_window_size(self):
        self.quit(self.create_app(), 800, 600)
        size = {'Window': {'width': '800', 'height': '600'}}
        self.assertEqual(self.read_config(), size)
        # An unknown size doesn't replace the saved one
        self.quit(self.create_app())
        self.assertEqual(self.read_config(), size)

    def test_unknown_window_size(self):
        self.quit(self.create_app())
        self.assertEqual(self.read_config(), {})

    def test_two_windows(self):
        first, second = self.create_app(), self.create_app()
        self.set_width(first, 100)
        self.quit(second, 800, 600)
        self.assertEqual(self.read_config(), {
            'man': {'width': '100'},
            'Window': {'width': '800', 'height': '600'}})

    def test_quit_when_saving_fails(self):
        app = self.create_app()
        # A directory can't be opened for writing, not even by root
        os.makedirs(self.config_file)
        with mock.patch.object(sys, 'stderr'):
            self.quit(app, 800, 600)
        os.rmdir(self.config_file)


class UIFileTest(unittest.TestCase):

    def test_handlers_exist(self):
        handlers = {signal.get('handler') for signal
                    in ElementTree.parse(UI).iter('signal')}
        self.assertTrue(handlers)
        for handler in sorted(handlers):
            with self.subTest(handler=handler):
                self.assertTrue(hasattr(gtkman.GTKMan, handler))

    def test_objects_exist(self):
        ids = {obj.get('id') for obj in ElementTree.parse(UI).iter('object')}
        with open(SCRIPT, encoding='utf-8') as f:
            used = re.findall(r"get_object\(\s*'(\w+)'\s*\)", f.read())
        self.assertTrue(used)
        self.assertEqual(sorted(set(used) - ids), [])


if __name__ == '__main__':
    unittest.main()
