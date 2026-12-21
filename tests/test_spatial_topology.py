from itertools import combinations
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from spatial_topology import plan


class SpatialTopologyTests(unittest.TestCase):
    def assert_connected(self, before, after, blocked=()):
        self.assertEqual(after[0], before[0])
        self.assertEqual({i: r[2:] for i, r in after.items()}, {i: r[2:] for i, r in before.items()})
        links = {i: set() for i in after}
        for (i, a), (j, b) in combinations([*after.items(), *((None, r) for r in blocked)], 2):
            if i is None:
                continue
            x, y, w, h = a
            u, v, s, t = b
            dx = min(x + w, u + s) - max(x, u)
            dy = min(y + h, v + t) - max(y, v)
            self.assertLessEqual(min(dx, dy), 0, (a, b))
            if j is not None and min(dx, dy) == 0 and max(dx, dy) > 0:
                links[i].add(j)
                links[j].add(i)
        seen, pending = set(), {0}
        while pending:
            i = pending.pop()
            seen.add(i)
            pending.update(links[i] - seen)
        self.assertEqual(seen, after.keys())

    def test_headset_motion_without_measured_desktop(self):
        row = {0: (-960, 0, 960, 600), 1: (0, 0, 960, 600), 2: (960, 0, 960, 600)}
        above = plan(row, {1: (0, 0), 2: (23, -421)}, [])
        self.assertEqual(above, {**row, 2: (0, -600, 960, 600)})
        after = plan(above, {1: (0, 0), 2: (1019, -84)}, [])
        self.assertEqual(after[2][0] - after[1][0], 960)
        self.assertEqual(after[2][1] - after[1][1], -79)
        self.assert_connected(row, after)

    def test_browser_straddles_both_terminals_without_a_visible_desktop(self):
        before = {0: (-4096, 0, 4096, 1152), 8: (0, -852, 1364, 852),
                  9: (1364, 0, 1364, 852), 10: (0, 0, 1364, 852)}
        centers = {8: (560, 100), 9: (1010, 540), 10: (305, 540)}
        after = plan(before, centers, [])
        self.assert_connected(before, after)
        left, right, top = after[10], after[9], after[8]
        self.assertEqual(left[0] + left[2], right[0])
        self.assertEqual(top[1] + top[3], left[1])
        self.assertEqual(left[1], right[1])
        self.assertTrue(400 < top[0] - left[0] < 600)
        self.assertEqual(plan(after, centers, []), after)

    def test_offset_survives_a_visible_desktop_and_mirrored_motion(self):
        before = {0: (0, 0, 1200, 800), 1: (1200, 0, 1200, 800)}
        for side in (-1, 1):
            for sign in (-1, 1):
                after = plan(before, {0: (0, 0), 1: (600 * side, 125 * sign)}, [])
                self.assertEqual(after[1][:2], (1200 * side, 250 * sign))
                self.assert_connected(before, after)

    def test_swapped_outputs_follow_centers_not_ids_or_gaps(self):
        before = {0: (-1920, -400, 960, 600), 65535: (-2880, -400, 960, 600), 3: (-960, -400, 960, 600)}
        centers = {3: (-7000, 500), 0: (150, 500), 65535: (620, 500)}
        self.assertEqual(plan(before, centers, []), {0: before[0], 65535: before[3], 3: before[65535]})

    def test_jitter_across_diagonal_does_not_switch_edges(self):
        before = {0: (0, 0, 1000, 600), 8: (1000, 0, 1000, 600)}
        self.assertEqual(plan(before, {0: (0, 0), 8: (999, -1001)}, []), before)

    def test_depth_only_motion_keeps_existing_bearings(self):
        row = {i: (i * 900, 0, 900, 600) for i in range(4)}
        self.assertEqual(plan(row, {i: (0, 0) for i in row}, []), row)

    def test_resize_closes_gap_and_preserves_centerline(self):
        before = {0: (0, 0, 1000, 600), 1: (1000, 0, 700, 400), 2: (2000, 0, 1000, 600)}
        after = plan(before, {0: (0, 0), 1: (1000, 0), 2: (2000, 0)}, [])
        self.assertEqual(after, {0: before[0], 1: (1000, 100, 700, 400), 2: (1700, 0, 1000, 600)})

    def test_two_neighbors_split_a_tall_edge(self):
        before = {0: (0, 0, 1000, 1200), 1: (1000, 300, 1000, 600), 2: (2000, 300, 1000, 600)}
        after = plan(before, {0: (0, 0), 1: (1000, -300), 2: (1000, 300)}, [])
        self.assertEqual(after, {0: before[0], 1: (1000, 0, 1000, 600), 2: (1000, 600, 1000, 600)})

    def test_l_then_full_grid_is_independent_of_insertion_order(self):
        cells = [(0, 0), (-1, 0), (0, -1), (1, 1), (1, 0), (-1, -1), (-1, 1), (0, 1), (1, -1)]
        for count in (3, 9):
            centers = {i: (x * 800, y * 500) for i, (x, y) in enumerate(cells[:count])}
            before = {i: (800 * i, 0, 800, 500) for i in centers}
            expected = {i: (x, y, 800, 500) for i, (x, y) in centers.items()}
            self.assertEqual(plan(before, centers, []), expected)
            self.assertEqual(plan(dict(reversed(before.items())), dict(reversed(centers.items())), []), expected)
            self.assertEqual(plan(expected, centers, []), expected)

    def test_slide_along_blocked_edge(self):
        before = {0: (0, 0, 1000, 600), 1: (2000, 0, 1000, 600)}
        blocked = [(1000, 0, 500, 300)]
        after = plan(before, {0: (0, 0), 1: (1000, 0)}, blocked)
        self.assertEqual(after[1], (1000, 300, 1000, 600))
        self.assert_connected(before, after, blocked)

    def test_smaller_neighbor_can_bridge_an_opening(self):
        before = {0: (0, 0, 1000, 1000), 1: (3000, 0, 900, 1000), 2: (3900, 0, 900, 400)}
        blocked = [(-1000, 0, 1000, 1000), (0, -500, 1000, 500), (0, 1000, 1000, 500),
                   (1000, -500, 900, 800), (1000, 700, 900, 800)]
        after = plan(before, {0: (0, 0), 1: (800, 0), 2: (850, 0)}, blocked)
        self.assert_connected(before, after, blocked)
        self.assertEqual(after[2], (1000, 300, 900, 400))
    def test_disconnected_unmeasured_desktop_docks_group_around_obstacle(self):
        before = {0: (-4000, -2000, 900, 600), 2: (1200, 0, 900, 600), 5: (2100, 0, 900, 600)}
        blocked = [(-3100, -2000, 1800, 1200)]
        centers = {2: (900, 10), 5: (0, 0)}
        after = plan(before, centers, blocked)
        self.assert_connected(before, after, blocked)
        self.assertEqual(after[2][:2], (after[5][0] + 900, after[5][1]))
        self.assertEqual(plan(after, centers, blocked), after)

    def test_crowded_mixed_modes_with_foreign_neighbors(self):
        before = {0: (0, 0, 1600, 900)}
        before.update({i: (2000 * i, 0, 640 + 100 * i, 480 + 128 * (i % 3)) for i in range(1, 9)})
        centers = {i: (i % 3 * 430, i // 3 * 275) for i in before}
        blocked = [(-1920, -600, 1920, 1080), (1600, -600, 1024, 1200)]
        after = plan(before, centers, blocked)
        self.assert_connected(before, after, blocked)
        self.assertEqual(after, plan(before, centers, list(reversed(blocked))))

    def test_unsafe_or_stale_measurement_leaves_input_unchanged(self):
        before = {0: (0, 0, 800, 500), 1: (800, 0, 800, 500)}
        wall = [(-800, 0, 800, 500), (800, 0, 800, 500), (0, -500, 800, 500), (0, 500, 800, 500)]
        for centers, blocked in [({1: (0, 0)}, wall), ({0: (0, 0), 1: (0, 1)}, wall),
                                 ({1: (0, 0)}, [(0, 0, 50, 50)]), ({2: (0, 0)}, [])]:
            snapshot = before.copy()
            with self.assertRaises(RuntimeError):
                plan(before, centers, blocked)
            self.assertEqual(before, snapshot)
