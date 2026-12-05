#!/usr/bin/env python3
"""Tests for the grid scorer. Needs numpy and one saved REFSCT store."""
import unittest

import numpy as np

import grid_scores as gs
import pair
import stores

STORE = next((s for s in stores.stores(pair.DATA / "refs") if s.name.startswith("refsct-1hr_")), None)


@unittest.skipUnless(STORE, "no saved store")
class Flashes(unittest.TestCase):
    def test_a_flash_marks_only_points_within_each_radius(self):
        grid = gs.Grid(gs.read(STORE / "latitude/0.0", "d"), gs.read(STORE / "longitude/0.0", "d"))
        rng = np.random.default_rng(1)
        for _ in range(50):
            lat, lon = rng.uniform(26, 48), rng.uniform(-118, -75)
            found = grid.hit(np.array([lat]), np.array([lon]))
            h = (np.sin(np.radians(grid.lat - lat) / 2) ** 2 + np.cos(np.radians(lat))
                 * np.cos(np.radians(grid.lat)) * np.sin(np.radians(grid.lon - lon) / 2) ** 2)
            km = 12742 * np.arcsin(np.sqrt(h))     # against every grid point
            for r, radius in enumerate(gs.RADII):
                np.testing.assert_array_equal(found[r], km <= radius)


if __name__ == "__main__":
    unittest.main()
