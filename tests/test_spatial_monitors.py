from pathlib import Path
import re
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import spatial_monitors as monitors


DESKTOP = 'SCREENFERRY-IPAD-0abc1234'
LEFT = 'SCREENFERRY-APP-0abc1234-1'
FAR = 'SCREENFERRY-APP-0abc1234-7'
OUTPUTS = {0: DESKTOP, 1: LEFT, 7: FAR}
CENTERS = {1: (-1000, 0), 7: (0, 0)}
CURRENT = {0: (0, 0, 1440, 900), 1: (-960, -100, 960, 600), 7: (-1920, -100, 960, 600)}
SWAP = {0: CURRENT[0], 1: CURRENT[7], 7: CURRENT[1]}


def screens(layout=CURRENT, focused=DESKTOP):
    def monitor(mid, name, x, y, w, h, scale=1, transform=0):
        return dict(id=mid, name=name, x=x, y=y, width=w, height=h, scale=scale,
                    transform=transform, refreshRate=59.94, focused=name == focused)
    return [monitor(10, DESKTOP, 0, 0, 2880, 1800, 2),
            monitor(11, LEFT, *layout[1]), monitor(15, FAR, *layout[7]),
            monitor(2, 'DP-1', 1440, -200, 2250, 1350, 1.5, 5),
            monitor(9, 'SCREENFERRY-APP-ff000000-1', 2340, 0, 960, 600)]


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.hypr = Mock(primary=DESKTOP)
        self.plan = self.enterContext(patch.object(monitors.spatial_topology, 'plan', return_value=SWAP))

    def arrange(self, *replies):
        self.hypr._json.side_effect = replies
        return monitors.arrange(self.hypr, OUTPUTS, CENTERS)

    def assertMoves(self, call, layout, ids):
        code = call.args[0]
        rules = re.findall(r'hl\.monitor\(\{([^}]*)\}\)', code)
        self.assertCountEqual(rules, [f'output="{OUTPUTS[i]}",position="{layout[i][0]}x{layout[i][1]}"'
                                      for i in ids])
        self.assertNotIn('hl.dispatch', code)

    def test_layout_is_logical_and_requires_every_session_display(self):
        raw = screens()
        raw[0].update(transform=3, width=1800, height=2880)
        self.assertEqual(monitors.read_layout(raw, OUTPUTS), CURRENT)
        with self.assertRaises(RuntimeError):
            monitors.read_layout(raw[1:], OUTPUTS)
        raw[1]['disabled'] = True
        with self.assertRaises(RuntimeError):
            monitors.read_layout(raw, OUTPUTS)

    def test_negative_swap_is_one_position_only_batch_and_waits_for_readback(self):
        with patch.object(monitors.time, 'sleep'):
            actual = self.arrange(screens(), screens(), screens(SWAP))
        self.assertEqual(actual, SWAP)
        self.plan.assert_called_once_with(CURRENT, CENTERS, [(1440, -200, 900, 1500), (2340, 0, 960, 600)])
        self.hypr._eval.assert_called_once()
        self.assertMoves(self.hypr._eval.call_args, SWAP, (1, 7))

    def test_fleet_arrangement_only_moves_app_outputs_without_warping_the_pointer(self):
        parent = 'SCREENFERRY-IPAD-112233440abc1234'
        self.hypr.primary = parent
        self.hypr.fleet = True
        before, after = screens(focused=LEFT), screens(SWAP, LEFT)
        before[0]['name'] = after[0]['name'] = parent
        self.hypr._json.side_effect = [before, after]
        self.assertEqual(monitors.arrange(self.hypr, OUTPUTS | {0: parent}, CENTERS), SWAP)
        self.hypr._eval.assert_called_once()
        self.assertMoves(self.hypr._eval.call_args, SWAP, (1, 7))
        with self.assertRaises(RuntimeError):
            monitors.arrange(self.hypr, {0: parent, 1: 'SCREENFERRY-APP-11223344-1', 7: FAR}, CENTERS)

    def test_unchanged_layout_does_not_touch_monitors_or_pointer(self):
        self.plan.return_value = CURRENT
        self.assertEqual(self.arrange(screens(focused=LEFT)), CURRENT)
        self.hypr._eval.assert_not_called()

    def test_rejects_unowned_names_wrong_ids_and_stale_measurements(self):
        for outputs in ({**OUTPUTS, 0: 'SCREENFERRY-IPAD-ff000000'}, {**OUTPUTS, 1: FAR},
                        {**OUTPUTS, 1: 'SCREENFERRY-APP-ff000000-1'}, {**OUTPUTS, 7: 'DP-1'},
                        {**OUTPUTS, 7: FAR + '"});hl.exit()'},
                        {**OUTPUTS, 65536: 'SCREENFERRY-APP-0abc1234-65536'}):
            with self.subTest(outputs=outputs), self.assertRaisesRegex(RuntimeError, 'session'):
                monitors.arrange(self.hypr, outputs, CENTERS)
        with self.assertRaisesRegex(RuntimeError, 'apps changed'):
            monitors.arrange(self.hypr, OUTPUTS, {1: (0, 0), 6: (960, 0)})
        self.hypr._eval.assert_not_called()

    def test_unsafe_plans_never_reach_the_compositor(self):
        for plan in ({0: CURRENT[0], 1: CURRENT[1]}, {**CURRENT, 0: (0, -1, 1440, 900)},
                     {**CURRENT, 1: (-960, -100, 900, 600)}, {**CURRENT, 7: CURRENT[1]},
                     {**CURRENT, 7: (1440, 1200, 960, 600)}):
            with self.subTest(plan=plan), self.assertRaises(RuntimeError):
                self.plan.return_value = plan
                self.arrange(screens())
        self.hypr._eval.assert_not_called()

    def test_partial_acceptance_restores_both_original_positions_and_reports_rejection(self):
        partial = {**CURRENT, 1: SWAP[1]}
        with patch.object(monitors.time, 'monotonic', side_effect=[0, .5, 1]), \
                self.assertRaisesRegex(RuntimeError, 'rejected'):
            self.arrange(screens(), screens(partial), screens())
        change, undo = self.hypr._eval.call_args_list
        self.assertMoves(change, SWAP, (1, 7))
        self.assertMoves(undo, CURRENT, (1, 7))

    def test_matching_positions_with_changed_refresh_are_not_success(self):
        rejected = screens(SWAP)
        rejected[1]['refreshRate'] = 60
        with self.assertRaisesRegex(RuntimeError, 'displays changed'):
            self.arrange(screens(), rejected, screens())
        self.assertMoves(self.hypr._eval.call_args, CURRENT, (1, 7))

    def test_failure_to_restore_is_reported(self):
        self.hypr._eval.side_effect = [RuntimeError('rejected'), RuntimeError('disconnected')]
        with self.assertRaisesRegex(RuntimeError, 'restored'):
            self.arrange(screens())

    def test_pointer_follows_only_the_moved_active_app_after_acceptance(self):
        above = {**CURRENT, 1: (-960, -700, 960, 600)}
        self.plan.return_value = above
        self.arrange(screens(focused=LEFT), dict(x=-900, y=-40), screens(above, LEFT))
        move, follow = self.hypr._eval.call_args_list
        self.assertMoves(move, above, (1,))
        self.assertIn('cursor.move({x=-900,y=-640})', follow.args[0])
        self.assertNotIn('dsp.focus', follow.args[0])

    def test_losing_focus_during_swap_never_pulls_pointer_back(self):
        self.arrange(screens(focused=LEFT), dict(x=-900, y=-40), screens(SWAP))
        self.hypr._eval.assert_called_once()
        self.assertMoves(self.hypr._eval.call_args, SWAP, (1, 7))
