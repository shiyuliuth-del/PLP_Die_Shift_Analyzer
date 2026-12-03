"""V88: debug launcher/licence bypass, OpenSSL compatibility and V87-only process rules."""
import io
import os
from pathlib import Path
import runpy
import sys
import types
import unittest
from unittest.mock import Mock, patch

from die_shift_studio import license_debug
from die_shift_studio.dependencies import verify
from die_shift_studio.openssl_compat import disable_legacy_provider
from die_shift_studio.license_core import IPV4_HWID, PRODUCT


ROOT = Path(__file__).resolve().parents[1]


class V88Tests(unittest.TestCase):
    def test_debug_authorization_requires_an_explicit_flag(self):
        with patch.dict(os.environ, {}, clear=False):
            for name in (*license_debug.FLAGS, license_debug.FROZEN_FLAG):
                os.environ.pop(name, None)
            self.assertIsNone(license_debug.authorization())
            os.environ['DSA_DEBUG'] = '1'
            with patch.object(sys, 'frozen', False, create=True):
                state = license_debug.authorization()
            self.assertIsNotNone(state)
            self.assertEqual(state.payload['machine_id'], '*')
            self.assertTrue(state.payload['debug'])
            self.assertEqual(state.payload['product_id'], PRODUCT)
            # A normal packaged installation cannot be unlocked by the flag alone.
            with patch.object(sys, 'frozen', True, create=True):
                self.assertIsNone(license_debug.authorization())
                os.environ[license_debug.FROZEN_FLAG] = '1'
                self.assertIsNotNone(license_debug.authorization())
        for name in (*license_debug.FLAGS, license_debug.FROZEN_FLAG):
            os.environ.pop(name, None)

    def test_openssl_compat_is_startup_safe_and_keeps_valid_config(self):
        with patch.dict(os.environ, {'OPENSSL_CONF': '/definitely/missing/openssl.cnf'}):
            self.assertIsInstance(disable_legacy_provider(), str)
            self.assertNotIn('OPENSSL_CONF', os.environ)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('OPENSSL_CONF', None)
            self.assertIsInstance(disable_legacy_provider(), str)

    def test_verify_accepts_optional_klayout_flag(self):
        lazy = verify(require_klayout=False)
        self.assertEqual(lazy['required_modules'], 'ready')
        self.assertEqual(lazy['klayout'], 'checked on demand')
        strict = verify(require_klayout=True)
        self.assertEqual(strict['klayout'], 'required')

    def test_source_debug_launch_uses_the_debug_authorization(self):
        frozen = types.ModuleType('die_shift_studio.frozen_support')
        frozen.prepare_runtime = Mock()
        frozen.hide_owned_console = Mock()
        frozen.smoke = Mock(return_value=0)
        deps = types.ModuleType('die_shift_studio.dependencies')
        deps.verify = Mock(return_value={'required_modules': 'ready'})
        gui = types.ModuleType('die_shift_studio.gui')
        launch = Mock(return_value=0)
        gui.launch = launch
        gate = types.ModuleType('die_shift_studio.license_ui')
        gate.require_activation = Mock(side_effect=AssertionError('debug source must not prompt'))
        core = types.ModuleType('die_shift_studio.license_core')
        from die_shift_studio.license_core import LicenseError
        core.LicenseError = LicenseError
        modules = {m.__name__: m for m in (frozen, deps, gui, gate, core)}
        with patch.dict(sys.modules, modules), patch.dict(os.environ, {'DSA_DEBUG': '1'}), \
             patch.object(sys, 'frozen', False, create=True), patch.object(sys, 'argv', [str(ROOT / 'main.py')]):
            with self.assertRaises(SystemExit) as result:
                runpy.run_path(str(ROOT / 'main.py'), run_name='__main__')
        self.assertEqual(result.exception.code, 0)
        authorization = launch.call_args.kwargs['authorization']
        self.assertIsNotNone(authorization)
        self.assertTrue(authorization.payload['debug'])
        frozen.hide_owned_console.assert_not_called()

    def test_debug_launcher_reports_startup_log_and_bypass(self):
        text = (ROOT / 'DieShiftAnalyze_RUN.bat').read_text(encoding='utf-8', errors='replace').lower()
        self.assertIn('dieshift_skip_license=1', text)
        self.assertIn('startup-error.log', text)
        self.assertIn(':debug', text)
        self.assertIn('typ', text)  # `type` dump of startup-error.log

    def test_only_per_network_rule_editing_remains(self):
        shape_menu = (ROOT / 'die_shift_studio' / 'shape_menu.py').read_text(encoding='utf-8')
        network_ui = (ROOT / 'die_shift_studio' / 'network_ui.py').read_text(encoding='utf-8')
        for obsolete in ('设置特定线宽', '设置特定线距', '特定线宽线距', '单独设置线宽'):
            self.assertNotIn(obsolete, shape_menu)
            self.assertNotIn(obsolete, network_ui)
        # V87's per-network replacement stays available from the right-click menu.
        self.assertIn('修改设计规则', network_ui)
        self.assertIn('add_actions', network_ui)


if __name__ == '__main__':
    unittest.main()
