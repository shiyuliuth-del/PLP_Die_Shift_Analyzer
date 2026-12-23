"""Pure-CPU convolution and rigid-transform reference checks."""
import unittest
import numpy as np
from scipy.signal import fftconvolve
from die_shift_studio import acceleration as acc
from die_shift_studio.probability_overlay import _add_footprint, _deposit


class SparseAndCpuTests(unittest.TestCase):
    def test_linear_footprint_matches_dense_fft_including_even_edges(self):
        rng = np.random.default_rng(32)
        for h, w in ((5, 7), (4, 2), (21, 19)):
            footprint = rng.random((h, w))
            center = np.array([2.75, 7.125])
            origin = np.array([-1., -2.])
            grid = np.zeros((11, 15))
            _add_footprint(grid, footprint, center, origin, 1., .37)
            expected = fftconvolve(_deposit(grid.shape, center[None, :], np.ones(1), origin, 1.) * .37, footprint, 'same')
            np.testing.assert_allclose(grid, expected, atol=1e-14)

    def test_cpu_shortcuts_preserve_fixed_points_and_true_pivots(self):
        rng = np.random.default_rng(32)
        p = rng.random((2048, 2)) * 200.
        c = np.array([[4., 60.], [20., 16.]])
        for t in (0., .03):
            z = np.array([[35., -12., t], [-35., 0., -t]])
            for owner in (np.zeros(len(p), int), np.full(len(p), -1), rng.integers(-1, 2, len(p))):
                np.testing.assert_allclose(acc.rigid_points(p, owner, c, z), acc._rigid_kernel(np, p, owner, c, z), atol=1e-12)
            np.testing.assert_allclose(acc.rigid_pose_batch(p, c[0], z), acc._pose_kernel(np, p, c[0], z), atol=1e-12)
