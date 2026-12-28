import asyncio
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from fleet_windows_demand import WindowsDemand
from fleet_media import FleetMedia


class WindowsDemandTests(unittest.IsolatedAsyncioTestCase):
    async def test_audio_only_camera_only_and_loss_of_known_support(self):
        demand = WindowsDemand('win')
        self.assertFalse(demand.camera)
        reader, done, masks = asyncio.StreamReader(), asyncio.Event(), asyncio.Queue()
        subscription = asyncio.create_task(demand.serve(reader, done, masks.put))
        for state, mask, active in [('A', 0, True), ('B', 1, True), ('6', 2, True),
                                    ('3', 3, False), ('e', 0, True), ('?', 0, False)]:
            demand.update(ord(state))
            self.assertEqual(await asyncio.wait_for(masks.get(), 1), mask)
            self.assertEqual(demand.camera, active)
        reader.feed_eof()
        await asyncio.wait_for(subscription, 1)
        with self.assertRaises(ValueError):
            demand.update(ord('8'))

    async def test_old_guest_is_distinct_from_monitor_loss(self):
        for data, exitcode in [(b'', 2), (b'0', 2), (b'', 255), (b'Invalid', 0)]:
            with self.subTest(data=data, exitcode=exitcode):
                demand = WindowsDemand('win')
                proc = Mock(stdout=asyncio.StreamReader(), wait=AsyncMock(return_value=exitcode))
                proc.stdout.feed_data(data)
                proc.stdout.feed_eof()
                with patch('asyncio.create_subprocess_exec', return_value=proc):
                    if not data and exitcode == 2:
                        await demand.monitor()
                        self.assertEqual((demand.audio, demand.camera), (3, True))
                    else:
                        with self.assertRaises((BrokenPipeError, ValueError)):
                            await demand.monitor()
                        self.assertEqual((demand.audio, demand.camera), (0, False))
                proc.stdin.close.assert_called_once()

    async def test_camera_mapping_alone_cannot_override_windows_idle_and_only_blanks_once(self):
        guest = WindowsDemand('win')
        media = FleetMedia(Mock(), Mock(), camera=dict(demand_check=Mock(return_value=True)))
        route = Mock(guest_demand=guest, camera_demanded=None, scope=(), deadlines={}, clocks={})
        media._owners['camera'] = route
        binding = Mock(role='camera')
        for state, mapping, expected in [('0', True, False), ('4', False, False), ('4', True, True),
                                         ('5', True, True), ('0', True, False), ('0', True, False)]:
            guest.update(ord(state))
            media._camera['demand_check'].return_value = mapping
            self.assertIs(await media._camera_demand(binding), expected)
        route.camera.blank.assert_called_once()

    async def test_pending_publication_reschedules_expiry_without_renewing_a_dropped_picture(self):
        media = FleetMedia(Mock(), Mock())
        route = SimpleNamespace(camera=Mock(next_action_ns=time.monotonic_ns() + 10**10),
                                picture=asyncio.Event(), done=asyncio.Event(), scope=(), deadlines={'camera': 1})
        loop = asyncio.get_running_loop()
        actions = asyncio.Queue()
        def advance():
            route.camera.next_action_ns = None
            loop.call_soon_threadsafe(actions.put_nowait, True)
            return route.camera.expire_picture.call_count == 2
        route.camera.expire_picture.side_effect = advance
        watcher = asyncio.create_task(media._watch_camera(route))
        try:
            await asyncio.sleep(0)
            for attempt in range(2):
                route.camera.next_action_ns = time.monotonic_ns()
                route.picture.set()
                await asyncio.wait_for(actions.get(), 1)
                async with asyncio.timeout(1):
                    while route.picture.is_set() or (attempt and route.deadlines['camera'] == 1):
                        await asyncio.sleep(0)
                if not attempt:
                    self.assertEqual(route.deadlines['camera'], 1)
            self.assertGreater(route.deadlines['camera'], time.monotonic())
        finally:
            route.done.set()
            route.picture.set()
            await asyncio.wait_for(watcher, 1)
