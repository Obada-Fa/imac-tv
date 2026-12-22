from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import display  # noqa: E402
from tests.test_display import LAPTOP_TV, ODD_RATES  # noqa: E402
from widgets import settings  # noqa: E402


class SettingsHelpersTest(unittest.TestCase):
    def test_modes_skip_interlaced_and_tag(self):
        hdmi = display.find_output(display.parse_xrandr(LAPTOP_TV), "HDMI-1")
        modes = settings.tv_modes(hdmi)
        self.assertEqual([m for m, _r, _t in modes], ["1920x1080", "1280x720", "720x576"])
        self.assertEqual(modes[0], ("1920x1080", 30.0, ["Current", "Recommended"]))
        self.assertEqual(modes[1], ("1280x720", 60.0, []))

    def test_rates_for_current_mode(self):
        tv = display.parse_xrandr(ODD_RATES)[0]
        self.assertEqual(settings.tv_rates(tv), [(60.0, False), (30.0, True), (29.97, False), (25.0, False),
                                                 (24.0, False), (23.98, False)])
        off = display.parse_xrandr(ODD_RATES)[1]
        self.assertEqual(settings.tv_rates(off), [])

    def test_labels(self):
        self.assertEqual(settings.fmt_mode("1920x1080"), "1920 × 1080")
        self.assertEqual(settings.fmt_mode("1280x720_60.00"), "1280 × 720")
        self.assertEqual(settings.fmt_rate(60.0), "60 Hz")
        self.assertEqual(settings.fmt_rate(59.94), "59.94 Hz")
        self.assertEqual(settings.output_label({"name": "eDP-1"}), "Built-in screen · eDP-1")
        self.assertEqual(settings.chunk([1, 2, 3, 4, 5, 6, 7], 5), [[1, 2, 3, 4, 5], [6, 7]])

    def test_ui_scale(self):
        import home
        self.assertEqual(home.ui_scale(1080), 1.0)
        self.assertAlmostEqual(home.ui_scale(720), 2 / 3)
        self.assertEqual(home.ui_scale(2160), 2.0)
        self.assertEqual(home.ui_scale(300), 0.5)


class CategoryNavigationTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        from unittest import mock
        from gi.repository import Gtk
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(display, 'DATA', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        patch_media = mock.patch.dict('os.environ', {'IMACTV_DATA_DIR': self.tmp.name})
        patch_media.start()
        self.addCleanup(patch_media.stop)
        from gi.repository import Gdk
        provider = Gtk.CssProvider()
        provider.load_from_data(settings.settings_css(2 / 3).encode())
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider, 600)
        self.shell = Gtk.Window()
        self.shell.px = lambda v: round(v * 2 / 3)
        self.shell.tops = {}
        self.shell.sheet = None
        self.shell.toast = mock.Mock()
        self.shell.show_pairing = mock.Mock()
        self.screen = settings.SettingsScreen(self.shell)
        self.shell.current = lambda: self.screen
        self.shell.focus_screen = lambda screen: (screen.last_focus or screen.first_focus([])).grab_focus()
        self.shell.add(self.screen)
        self.shell.set_default_size(1280, 720)
        self.shell.show_all()
        self.drain()
        self.addCleanup(self.shell.destroy)

    def drain(self):
        from gi.repository import Gtk
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)

    def test_rail_content_back_and_refresh_focus(self):
        screen = self.screen
        self.assertEqual(screen.category, 'Appearance')
        screen.tabs[1].grab_focus()
        self.drain()
        self.assertEqual(screen.category, 'Ambient')
        self.assertTrue(screen.handle_key('Right'))
        self.drain()
        target = self.shell.get_focus()
        self.assertIn(target, [b for row in screen.rows for b in row])
        key = target.sel_key
        screen.loaded([])
        self.drain()
        self.assertEqual(self.shell.get_focus().sel_key, key)
        self.assertTrue(screen.handle_key('Escape'))
        self.assertIs(self.shell.get_focus(), screen.tabs[1])
        screen.loaded([])
        self.assertIs(self.shell.get_focus(), screen.tabs[1])

    def test_bubbles_preserves_values_and_categories_render(self):
        import widgets
        widgets.save_keys(display.DATA, {'style': 'bubbles', 'node_shape': 'octagon', 'visualizer': True})
        self.screen.render()
        node = next(b for row in self.screen.rows for b in row if b.sel_key == ('setting', 'node_shape'))
        self.assertFalse(node.get_sensitive())
        for category in settings.settings_model.CATEGORIES:
            self.screen.select_category(category)
            self.drain()
        self.assertLessEqual(self.screen.get_preferred_height().minimum_height, 720)
        cfg = widgets.load_config(display.DATA)
        self.assertEqual(cfg['node_shape'], 'octagon')
        self.assertTrue(cfg['visualizer'])

    def test_remembers_control_across_categories_and_rebuild(self):
        screen = self.screen
        screen.enter_category('Playback')
        self.drain()
        target = screen.rows[-1][0]
        target.grab_focus()
        screen.track_focus(target)
        screen.reveal(target)
        self.drain()
        screen.remember()
        key = target.sel_key
        screen.enter_category('Ambient')
        screen.enter_category('Playback')
        self.drain()
        self.assertEqual(self.shell.get_focus().sel_key, key)
        screen.track_focus(self.shell.get_focus())
        screen.remember()
        restored = settings.SettingsScreen(self.shell)
        self.assertEqual(restored.category, 'Playback')
        self.assertEqual(restored.last_focus.sel_key, key)
        restored.destroy()

    def test_update_controls_follow_live_status(self):
        from unittest import mock
        screen = self.screen
        screen.select_category('System')
        screen.update_system_status({'updates': {'message': 'One update available', 'can_update': True}})
        self.assertEqual(screen.update_status.get_text(), 'One update available')
        self.assertTrue(screen.update_check.get_sensitive())
        self.assertTrue(screen.update_install.get_sensitive())
        with mock.patch.object(screen, 'apply_setting') as action:
            screen.update_install.press()
            action.assert_called_once_with('update_install', {})
        screen.update_system_status({'deps': {'text': 'Missing: UxPlay (AirPlay)'}})
        self.assertEqual(screen.deps_status.get_text(), 'Missing: UxPlay (AirPlay)')
        screen.update_system_status({'updates': {'message': 'Restarting…', 'busy': True}})
        self.assertFalse(screen.update_check.get_sensitive())
        self.assertFalse(screen.update_install.get_sensitive())

    def test_drawn_rail_and_rows(self):
        from widgets import glass
        screen = self.screen
        self.assertTrue(all(isinstance(t, glass.RailNode) for t in screen.tabs))
        self.assertEqual([t.selected for t in screen.tabs], [t.sel_key[1] == 'Appearance' for t in screen.tabs])
        screen.tabs[2].grab_focus()
        self.drain()
        self.assertEqual([t.selected for t in screen.tabs], [i == 2 for i in range(len(screen.tabs))])
        screen.select_category('Appearance')
        rows = [b for row in screen.rows for b in row]
        self.assertTrue(any(isinstance(b, glass.PictureTile) for b in rows))
        toggle = next(b for b in rows if b.sel_key == ('setting', 'transparency'))
        self.assertIsInstance(toggle, glass.GlassRow)
        self.assertIs(toggle.toggle, True)

    def test_ok_on_a_switch_flips_it(self):
        from unittest import mock
        screen = self.screen
        screen.select_category('Appearance')
        row = next(b for r in screen.rows for b in r if b.sel_key == ('setting', 'visual_effects'))
        with mock.patch.object(screen, 'apply_setting') as apply:
            row.press()
        apply.assert_called_once_with('setting_set', {'key': 'visual_effects', 'value': False}, ('setting', 'visual_effects'))

    def test_connections_shows_home_qr_card(self):
        self.shell.net = {'connected': True, 'type': 'wifi', 'ssid': 'Home', 'signal': 80, 'ip': '10.0.0.2'}
        self.shell.code = '123456'
        self.screen.select_category('Connections')
        self.drain()
        self.assertIsNotNone(self.screen.qr_refresh)
        self.assertEqual(self.screen.signal.line(), 'Home  ·  10.0.0.2')
        self.assertEqual(settings.glass.signal_level(self.shell.net), 4)
        keys = [b.sel_key for r in self.screen.rows for b in r]
        self.assertIn(('access', 'other_phones'), keys)
        self.assertIn(('torbox', 'key'), keys)
        for key in (('arabic', 'user'), ('arabic', 'pass'), ('arabic', 'save'), ('arabic', 'tmdb')):
            self.assertIn(key, keys)
        self.assertIn('Not signed in', self.screen.arabic_status.get_text())

    def test_plain_switches_render(self):
        import widgets
        from widgets import glass
        widgets.save_keys(display.DATA, {'transparency': False, 'visual_effects': False, 'tile_shape': 'chamfer',
                                         'node_shape': 'octagon'})
        self.screen.render()
        self.drain()
        self.assertEqual(self.screen.look.key(), ('octagon', 'chamfer', False, False))
        self.assertFalse(self.screen.backdrop.transparency)
        self.assertEqual(self.screen.tabs[0].look.node_shape, 'octagon')
        row = next(b for r in self.screen.rows for b in r if isinstance(b, glass.GlassRow))
        row.grab_focus()
        row.on_focus()
        self.assertEqual(row.f, float(row.has_focus()))   # snapped, no easing
        self.assertNotIn(row, glass.TICKER.live)
        glass.TICKER.last -= 1
        glass.TICKER.step()                                # whatever was easing settles; the timer stops
        self.assertEqual(glass.TICKER.src, 0)


    def network_page(self):
        """Settings -> Network over a stand-in controller: [(action, params)] of what the page asked for."""
        from unittest import mock
        calls = []

        def fake_cmd(action, params=None, timeout=3):
            calls.append((action, dict(params or {})))
            return {'ok': True, 'result': {action: self.shell.net_devices[action], 'done': True, 'message': 'Done'}}

        class Now:
            def __init__(self, target=None, daemon=None):
                self.target = target

            def start(self):
                self.target()
        for patch in (mock.patch.object(settings, 'cmd', fake_cmd), mock.patch.object(settings.threading, 'Thread', Now)):
            patch.start()
            self.addCleanup(patch.stop)
        self.shell.open_sheet = mock.Mock()
        self.shell.close_sheet = mock.Mock()
        self.shell.net_devices = {
            'wifi': {'available': True, 'enabled': True, 'ssid': 'Home', 'signal': 70, 'ethernet': False,
                     'networks': [{'ssid': 'Home', 'signal': 70, 'secure': True, 'active': True, 'saved': True},
                                  {'ssid': 'Upstairs', 'signal': 50, 'secure': True, 'active': False, 'saved': False},
                                  {'ssid': 'Cafe', 'signal': 30, 'secure': False, 'active': False, 'saved': False}]},
            'bluetooth': {'available': True, 'enabled': True, 'scanning': False,
                          'devices': [{'address': 'AA', 'name': 'Speaker', 'kind': 'audio', 'paired': True,
                                       'connected': True, 'rssi': None, 'battery': None},
                                      {'address': 'BB', 'name': 'Pad', 'kind': 'gamepad', 'paired': False,
                                       'connected': False, 'rssi': -60, 'battery': None}]}}
        self.screen.enter_category('Network')
        self.drain()
        return calls

    def row(self, key):
        return next(b for row in self.screen.rows for b in row if b.sel_key == key)

    def test_network_asks_for_a_password_then_connects(self):
        calls = self.network_page()
        self.assertEqual(self.shell.get_focus().sel_key, ('wifi', 'power'))
        self.row(('wifi', 'net', 'Upstairs')).on_activate()
        self.drain()
        entry = self.shell.get_focus()
        self.assertEqual(entry.sel_key, ('wifi', 'password'))
        entry.set_text('short')
        self.row(('wifi', 'join')).on_activate()
        self.assertFalse(any(p.get('cmd') == 'connect' for _a, p in calls))
        entry.set_text('long enough')
        self.screen.net_refresh()                                        # a scan answer redraws the page mid-typing
        self.assertEqual(self.screen.wifi_entry.get_text(), 'long enough')
        self.row(('wifi', 'join')).on_activate()
        self.drain()
        self.assertIn(('wifi', {'cmd': 'connect', 'ssid': 'Upstairs', 'password': 'long enough'}), calls)
        self.assertEqual(self.shell.get_focus().sel_key, ('wifi', 'net', 'Upstairs'))
        self.assertFalse(any(b.sel_key == ('wifi', 'password') for row in self.screen.rows for b in row))
        self.row(('wifi', 'net', 'Cafe')).on_activate()                 # open network: straight in
        self.assertIn(('wifi', {'cmd': 'connect', 'ssid': 'Cafe', 'password': ''}), calls)
        self.row(('wifi', 'net', 'Home')).on_activate()                 # connected: stay or forget
        self.assertEqual(self.shell.open_sheet.call_count, 1)

    def test_network_pairs_new_bluetooth_devices_and_asks_about_known_ones(self):
        calls = self.network_page()
        self.row(('bt', 'dev', 'BB')).on_activate()
        self.assertIn(('bluetooth', {'cmd': 'connect', 'address': 'BB'}), calls)
        self.row(('bt', 'dev', 'AA')).on_activate()
        self.assertEqual(self.shell.open_sheet.call_count, 1)
        self.row(('bt', 'scan')).on_activate()
        self.assertIn(('bluetooth', {'cmd': 'scan'}), calls)
        self.row(('bt', 'power')).on_activate()
        self.assertIn(('bluetooth', {'cmd': 'power', 'on': False}), calls)


if __name__ == "__main__":
    unittest.main()
