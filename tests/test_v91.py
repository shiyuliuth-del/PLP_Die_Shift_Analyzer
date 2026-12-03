"""V91: the command-line entry uses the same debug licence bypass as the GUI."""
from pathlib import Path
import unittest

from die_shift_studio import __version__


ROOT = Path(__file__).resolve().parents[1]


class V91Tests(unittest.TestCase):
    def test_version_is_v91_or_newer(self):
        self.assertGreaterEqual(int(__version__[1:]),91)

    def test_cli_entry_honours_debug_licence_bypass(self):
        source = (ROOT / 'die_shift_studio' / '__main__.py').read_text(encoding='utf-8')
        self.assertIn('from .license_debug import enabled as license_bypass', source)
        self.assertIn('if not license_bypass():', source)
        self.assertIn('installed_authorization()', source)
        self.assertIn('DIESHIFT_SKIP_LICENSE', source)
        # The bypass must use the same guard as the GUI path, including the
        # packaged-build opt-in check inherited from license_debug.enabled().
        import die_shift_studio.license_debug as debug
        self.assertIn('DIESHIFT_ALLOW_FROZEN_DEBUG', debug.FROZEN_FLAG)


if __name__ == '__main__':
    unittest.main()
