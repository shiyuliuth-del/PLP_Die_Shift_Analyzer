"""Geometry contracts: CPU coordinate blending matches rigid endpoints."""
import unittest
import numpy as np
from die_shift_studio.preview import rigid_transform


class V18Tests(unittest.TestCase):
    def test_blend_formula_matches_rigid_endpoints(self):
        from die_shift_studio.acceleration import blend_points
        rng = np.random.default_rng(18)
        xy = rng.normal(size=(500, 2)) * 100
        center = np.array([37., -45])
        z = np.array([-35., -35., -.017])
        for method in ('bezier', 'arc'):
            for w in (np.zeros(500), np.ones(500), rng.random(500)):
                expected = blend_points(xy, w, center, z, method, 30)
                if np.all(w == 0):
                    np.testing.assert_allclose(expected, xy, atol=1e-10)
                if np.all(w == 1):
                    np.testing.assert_allclose(expected, rigid_transform(xy, center, z), atol=1e-10)


if __name__ == '__main__':
    unittest.main()
