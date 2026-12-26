import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from fleet_usb import Capabilities, Connection, Lease, Peripheral, UsbPlanner, detect


PRINTER = Peripheral('dev1', 'plug1', '2-3.1', 123, 456, 's1', 0, 1, ((7, 1, 2),))
REQUEST = Lease('desk', 'dev1', 1, 'usb', PRINTER, 'link1')
EXPORT = Capabilities('linux', True, False)
IMPORT = Capabilities('linux', False, True)
LINK = Connection(REQUEST, True, False, EXPORT, IMPORT)


class UsbTests(unittest.TestCase):
    def setUp(self):
        self.planner = UsbPlanner()

    def test_detect_requires_tools_and_loaded_driver_interfaces(self):
        with TemporaryDirectory(dir='.') as directory:
            root = Path(directory)
            tools = {'usbip': 'client', 'usbipd': 'daemon'}

            def probe(platform='linux'):
                return detect(platform=platform, sysfs=root, which=tools.get)

            self.assertEqual(probe(), Capabilities('linux', False, False))
            driver = root / 'bus/usb/drivers/usbip-host'
            driver.mkdir(parents=True)
            for name in ('bind', 'unbind', 'match_busid'):
                (driver / name).touch()
            self.assertEqual(probe(), EXPORT)
            vhci = root / 'devices/platform/vhci_hcd.0'
            vhci.mkdir(parents=True)
            for name in ('attach', 'detach', 'status'):
                (vhci / name).touch()
            self.assertEqual(probe(), Capabilities('linux', True, True))
            self.assertEqual(probe('ios'), Capabilities('ios', False, False))
            del tools['usbipd']
            self.assertEqual(probe(), IMPORT)
            tools.clear()
            self.assertEqual(probe(), Capabilities('linux', False, False))

    def test_requires_exact_approval_and_private_supported_endpoints(self):
        ios = Capabilities('ios', True, True)
        for change in (dict(private=False), dict(lan_listener=True), dict(lan_listener=None),
                       dict(exporter=ios), dict(importer=ios), dict(exporter=IMPORT),
                       dict(importer=EXPORT), dict(approved_selection=None),
                       dict(approved_selection=replace(REQUEST, workspace_id='other')),
                       dict(approved_selection=replace(REQUEST, connection_id='other')),
                       dict(approved_selection=replace(REQUEST, generation=2))):
            with self.subTest(change=change), self.assertRaises(PermissionError):
                self.planner.select(REQUEST, replace(LINK, **change), [PRINTER])

    def test_no_display_media_or_wildcard_authority(self):
        for change in ([dict(role=r) for r in ('display', 'mic', 'speaker', 'camera', '*')]
                       + [dict(device_id='*'), dict(workspace_id=''), dict(device_id='other'),
                          dict(generation=True), dict(connection_id='*')]):
            request = replace(REQUEST, **change)
            with self.subTest(change=change), self.assertRaises(PermissionError):
                self.planner.select(request, replace(LINK, approved_selection=request), [PRINTER])

    def test_no_broad_composite_hub_hid_storage_media_or_unknown_export(self):
        changes = [dict(interfaces=((code, 1, 2),)) for code in (9, 3, 8, 1, 14, 255)]
        changes += [dict(device_class=9), dict(device_class=239), dict(configurations=2),
                    dict(interfaces=()), dict(interfaces=PRINTER.interfaces + ((1, 1, 0),)),
                    dict(serial=''), dict(attachment_id=''), dict(busid='*'), dict(busid='2-3,2-4')]
        for change in changes:
            p = replace(PRINTER, **change)
            request = replace(REQUEST, peripheral=p)
            with self.subTest(change=change), self.assertRaises(PermissionError):
                self.planner.select(request, replace(LINK, approved_selection=request), [p])

    def test_missing_duplicate_and_ambiguous_serial(self):
        duplicate = replace(PRINTER, device_id='dev2', busid='2-4', attachment_id='plug2')
        for inventory in ([], [PRINTER, PRINTER], [PRINTER, duplicate], [duplicate]):
            with self.subTest(inventory=inventory), self.assertRaises(PermissionError):
                self.planner.select(REQUEST, LINK, inventory)

    def test_unplug_and_replacement_never_unbind_reused_bus_or_auto_attach(self):
        for inventory in ([], [replace(PRINTER, attachment_id='plug2')],
                          [replace(PRINTER, serial='s2')], [replace(PRINTER, device_id='dev2')]):
            planner = UsbPlanner()
            planner.select(REQUEST, LINK, [PRINTER])
            plans = planner.reconcile(inventory, {'link1': LINK})
            self.assertEqual([p.operations for p in plans],
                             [('withdraw-private-access', 'detach-owned-import')])
            self.assertEqual(planner.reconcile([PRINTER], {'link1': LINK}), [])
            with self.assertRaises(PermissionError):
                planner.select(REQUEST, LINK, [PRINTER])

    def test_exclusive_selection_and_stale_revoke(self):
        plan = self.planner.select(REQUEST, LINK, [PRINTER])
        self.assertEqual(plan.operations, ('bind-selected', 'expose-private-only', 'attach-selected'))
        newer = replace(REQUEST, workspace_id='other', generation=2)
        link = replace(LINK, approved_selection=newer)
        with self.assertRaises(PermissionError):
            self.planner.select(newer, link, [PRINTER])
        self.assertIsNone(self.planner.revoke(replace(REQUEST, workspace_id='other'), [PRINTER]))
        self.assertIn('unbind-owned-export', self.planner.revoke(REQUEST, [PRINTER]).operations)
        self.planner.select(newer, link, [PRINTER])
        self.assertIsNone(self.planner.revoke(REQUEST, [PRINTER]))
        self.assertEqual(self.planner.reconcile([PRINTER], {})[0].lease, newer)

    def test_link_changes_withdraw_only_affected_device(self):
        other = replace(PRINTER, device_id='dev2', serial='s2', busid='2-4', attachment_id='plug2')
        request = replace(REQUEST, device_id='dev2', peripheral=other, connection_id='link2')
        inventory = [PRINTER, other]
        self.planner.select(REQUEST, LINK, inventory)
        self.planner.select(request, replace(LINK, approved_selection=request), inventory)
        links = {'link1': LINK, 'link2': replace(LINK, approved_selection=request, lan_listener=True)}
        self.assertEqual([p.lease for p in self.planner.reconcile(inventory, links)], [request])
        self.assertEqual(self.planner.revoke(REQUEST, inventory).lease, REQUEST)
