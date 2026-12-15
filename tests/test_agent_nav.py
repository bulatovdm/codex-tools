import pathlib
import sys
import unittest
from unittest.mock import Mock, patch

with patch.object(sys, 'path', [str(pathlib.Path(__file__).parents[1] / 'scripts'), *sys.path]):
    import agent_nav as nav
    import agent_popup
    import status


ROOT = '00000000-0000-4000-8000-000000000001'
OTHER = '00000000-0000-4000-8000-000000000002'
TARGET = '00000000-0000-4000-8000-000000000003'
FAMILY = [ROOT, TARGET, OTHER]


def composer(native=ROOT, draft=''):
    lines = [
        '› /subagents  switch between this session’s subagents' if draft == '/subagents' else '',
        '────',
        '› ' + (draft or 'Ask Codex to do anything'),
        '────',
        '  Model · Context 80% left · ' + native,
        '  ← for agents · ? for shortcuts',
    ]
    return nav.Screen(lines, 2 + len(draft), 2)


def picker(*rows):
    lines = [
        '  Subagents',
        '  Select an agent to watch. ⌥← previous, ⌥→ next.',
        *rows,
        '  enter select · esc back',
    ]
    return nav.Screen(lines, 0, 0)


class FakeTerminal:
    def __init__(self, *screens):
        self.views = iter(screens)
        self.sent = []

    def screen(self):
        return next(self.views)

    def send(self, *keys, composer_x=None):
        self.sent.extend(keys)

    def wait(self, check, message):
        view = self.screen()
        if not check(view):
            raise nav.Blocked(message)
        return view


class NavigationTests(unittest.TestCase):
    def test_selects_by_uuid_not_panel_order_or_duplicate_name(self):
        typed = composer(draft='/subagents')
        menu = picker('› 1. • Main  ' + ROOT, '  2. • Test  ' + OTHER, '  3. • Test  ' + TARGET)
        terminal = FakeTerminal(composer(), typed, typed, menu, menu, composer(TARGET))
        nav.navigate(terminal, FAMILY, nav.agent_key(TARGET))
        self.assertEqual(terminal.sent, ['/subagents', 'Enter', '3'])

    def test_paging_moves_only_inside_picker_and_confirms_selection(self):
        first = picker('› 1. • Main  ' + ROOT, '↓')
        last = picker('↑', '      • Test  ' + TARGET, '›     • Other  ' + OTHER)
        selected = picker('↑', '›     • Test  ' + TARGET, '      • Other  ' + OTHER)
        terminal = FakeTerminal(first, last, last, selected, selected, composer(TARGET))
        nav.navigate(terminal, FAMILY, nav.agent_key(TARGET))
        self.assertEqual(terminal.sent, ['PageDown', 'Up', 'Enter'])

    def test_search_can_cross_initial_page_after_home(self):
        # The picker opens on Socrates (17). Home and two PageDown presses
        # lead back to the same eight rows, with Kant still below the fold.
        ids = [f'00000000-0000-4000-8000-{i:012d}' for i in range(20)]

        def page(first, cursor):
            rows = []
            if first > 1:
                rows.append('↑')
            for n in range(first, first + 8):
                marker = '›' if n == cursor else ' '
                digit = f'{n}.' if n < 10 else '  '
                rows.append(f'{marker} {digit} • Agent{n}  {ids[n]}')
            if first + 7 < 19:
                rows.append('↓')
            return picker(*rows)

        initial = page(10, 17)
        last = page(12, 19)
        selected = page(12, 18)
        terminal = FakeTerminal(
            initial,
            page(1, 1),
            page(2, 9),
            initial,
            last,
            last,
            selected,
            selected,
            composer(ids[18]),
        )
        nav.navigate(terminal, ids[1:], nav.agent_key(ids[18]))
        self.assertEqual(terminal.sent, ['Home', 'PageDown', 'PageDown', 'PageDown', 'Up', 'Enter'])

    def test_repeated_forward_page_still_stops_without_selection(self):
        first = picker('› 1. • Main  ' + ROOT, '↓')
        second = picker('↑', '› 2. • Other  ' + OTHER, '↓')
        terminal = FakeTerminal(first, second, first)
        with self.assertRaises(nav.Blocked):
            nav.navigate(terminal, FAMILY, nav.agent_key(TARGET))
        self.assertEqual(terminal.sent, ['PageDown', 'PageDown'])

    def test_draft_wrong_family_and_stale_target_do_not_send_keys(self):
        for view in (composer(draft='draft'), composer('unknown'), composer(draft='Ask Codex to do anything')):
            terminal = FakeTerminal(view)
            with self.assertRaises(nav.Blocked):
                nav.navigate(terminal, FAMILY, nav.agent_key(TARGET))
            self.assertFalse(terminal.sent)
        terminal = FakeTerminal(composer())
        with self.assertRaises(nav.Blocked):
            nav.navigate(terminal, [ROOT], nav.agent_key(TARGET))
        self.assertFalse(terminal.sent)

    def test_changed_input_does_not_press_enter(self):
        terminal = FakeTerminal(composer(), composer(draft='/subagents'), composer(draft='/subagents x'))
        with self.assertRaises(nav.Blocked):
            nav.navigate(terminal, FAMILY, nav.agent_key(TARGET))
        self.assertEqual(terminal.sent, ['/subagents'])

    def test_truncated_ambiguous_or_reordered_menu_stops_before_selection(self):
        good = picker('› 1. • Main  ' + ROOT, '  2. • Agent  ' + TARGET)
        for menu in (
            picker('› 1. • Main  ' + ROOT, '  2. • Agent  ' + TARGET[:18] + '…'),
            picker('› 1. • Main  ' + ROOT, '  1. • Agent  ' + TARGET),
            picker('› 1. • Main  ' + ROOT, '  2. • Agent  ' + OTHER),
        ):
            terminal = FakeTerminal(good, menu)
            with self.assertRaises(nav.Blocked):
                nav.navigate(terminal, FAMILY, nav.agent_key(TARGET))
            self.assertFalse(terminal.sent)

    def test_multiple_clients_are_rejected(self):
        terminal = nav.Terminal.__new__(nav.Terminal)
        terminal.pane = '%0'
        terminal.call = Mock(return_value='2 1 0 0 2 24')
        with self.assertRaises(nav.Blocked):
            terminal.screen()

    def test_only_complete_agent_names_have_ranges(self):
        agents = [
            ('Основной: title', status.AgentStyle('main', ROOT)),
            ('Test — работает', status.AgentStyle('working', TARGET, True)),
            ('x' * 100 + ' — готов', status.AgentStyle('', OTHER)),
        ]
        line = status.panel_header(80, {'project': 'project'}, {}, agents)
        self.assertIn('#[range=user|' + nav.agent_key(ROOT) + ']Основной#[norange]', line)
        self.assertIn('#[range=user|' + nav.agent_key(TARGET) + ']Test ●#[norange]', line)
        self.assertNotIn(nav.agent_key(OTHER), line)


class AgentPopupTests(unittest.TestCase):
    def setUp(self):
        self.rows = agent_popup.entries([
            ('Основной: title', status.AgentStyle('main', ROOT)),
            ('Test — работает', status.AgentStyle('working', TARGET, True)),
            ('▶ Test — готов', status.AgentStyle('selected', OTHER, finished=100)),
            ('закрыты: 0', False),
        ])

    def choose(self, keys, click_y=None):
        screen = Mock()
        screen.getmaxyx.return_value = (6, 60)
        screen.getch.side_effect = keys
        mouse = (0, 3, click_y, 0, agent_popup.curses.BUTTON1_PRESSED)
        with patch.object(agent_popup.curses, 'curs_set'), \
                patch.object(agent_popup.curses, 'mousemask'), \
                patch.object(agent_popup.curses, 'mouseinterval'), \
                patch.object(agent_popup.curses, 'has_colors', return_value=False), \
                patch.object(agent_popup.curses, 'getmouse', return_value=mouse):
            return agent_popup.popup(screen, lambda: self.rows)

    def test_selects_by_click_after_scrolling_past_first_page(self):
        self.assertEqual(len(self.rows), 3)
        self.assertEqual(self.rows[1][2], 'работает')
        self.assertTrue(self.rows[2][2].startswith('готов'))
        keys = [agent_popup.curses.KEY_END, agent_popup.curses.KEY_MOUSE]
        self.assertEqual(self.choose(keys, 3), OTHER)

    def test_keyboard_selection_and_cancel(self):
        self.assertEqual(self.choose([agent_popup.curses.KEY_DOWN, 10]), TARGET)
        self.assertEqual(self.choose([10]), ROOT)
        self.assertIsNone(self.choose([27]))
        self.assertIsNone(self.choose([agent_popup.curses.KEY_MOUSE, ord('q')], 0))
