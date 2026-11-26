import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tuya_control import control, diagnose, import_wizard, load_config, write_config

ITEM = {"id": "test-device", "ip": "192.168.0.100", "local_key": "0123456789abcdef", "version": 3.3}  # antislop: ignore -- synthetic credential fixture


class ControllerTests(unittest.TestCase):
    def test_malformed_state_retries_without_writing(self):
        for response in ({'dps': None}, {'dps': []}, {'Err': 'fake-error'}, None):
            with self.subTest(response=response):
                device = Mock()
                device.status.return_value = response
                factory = Mock(return_value=device)
                with self.assertRaises(RuntimeError):
                    control(ITEM, 'off', factory, sleep=lambda _: None)
                self.assertEqual(factory.call_count, 3)
                self.assertEqual(device.close.call_count, 3)
                device.set_status.assert_not_called()

    def test_unreachable_device_and_failed_cleanup_remain_bounded(self):
        device = Mock()
        device.status.side_effect = TimeoutError('synthetic timeout')
        device.close.side_effect = OSError('synthetic close failure')
        factory = Mock(return_value=device)
        with self.assertRaises(RuntimeError):
            control(ITEM, 'off', factory, sleep=lambda _: None)
        self.assertEqual(factory.call_count, 3)
        self.assertEqual(device.close.call_count, 3)

    def test_failed_close_does_not_mask_verified_success(self):
        device = Mock()
        device.status.return_value = {'dps': {'1': True}}
        device.close.side_effect = OSError('synthetic close failure')
        self.assertEqual(control(ITEM, 'on', Mock(return_value=device)),
                         {'power': 'on', 'changed': False})

    def test_lost_write_reply_rechecks_before_retrying(self):
        first, second = Mock(), Mock()
        first.status.return_value = {'dps': {'1': False}}
        first.set_status.side_effect = TimeoutError('synthetic lost reply')
        second.status.return_value = {'dps': {'1': True}}
        result = control(ITEM, 'on', Mock(side_effect=[first, second]), sleep=lambda _: None)
        self.assertEqual(result['power'], 'on')
        second.set_status.assert_not_called()

    def test_invalid_config_shapes_and_fields(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'devices.json'
            with self.assertRaises(FileNotFoundError):
                load_config(path, 'monitor-plug')
            for data in ([], {}, {'monitor-plug': None}, {'monitor-plug': {}},
                         *({'monitor-plug': ITEM | {field: value}} for field, value in (
                             ('ip', 123), ('ip', True), ('ip', []), ('ip', 'invalid'),
                             ('version', True), ('version', '3.3'), ('version', 4),
                             ('switch_dp', True), ('switch_dp', 0), ('switch_dp', 256),
                             ('local_key', 'short'), ('id', '')))):
                with self.subTest(data=data):
                    path.write_text(json.dumps(data))
                    path.chmod(0o600)
                    with self.assertRaises(ValueError):
                        load_config(path, 'monitor-plug')
            for contents in (b'{broken', b'\xff', b'[' * 2000):
                path.write_bytes(contents)
                with self.assertRaisesRegex(ValueError, 'valid UTF-8 JSON'):
                    load_config(path, 'monitor-plug')

    def test_atomic_config_failure_preserves_original(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'devices.json'
            path.write_text('{}\n')
            path.chmod(0o600)
            for operation in ('os.fsync', 'os.replace'):
                with self.subTest(operation=operation), patch('tuya_control.' + operation,
                        side_effect=OSError('synthetic disk failure')):
                    with self.assertRaises(OSError):
                        write_config(path, {'monitor-plug': ITEM})
                    self.assertEqual(path.read_text(), '{}\n')
                    self.assertEqual(list(Path(folder).iterdir()), [path])
            write_config(path, {'monitor-plug': ITEM})
            self.assertEqual(load_config(path, 'monitor-plug'), ITEM)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_no_write_when_already_on(self):
        device = Mock()
        device.status.return_value = {"dps": {"1": True}}
        self.assertEqual(control(ITEM, "on", Mock(return_value=device))["changed"], False)
        device.set_status.assert_not_called()
        device.close.assert_called_once()

    def test_write_verified(self):
        device = Mock()
        device.status.side_effect = [{"dps": {"1": False}}, {"dps": {"1": True}}]
        self.assertEqual(control(ITEM, "on", Mock(return_value=device), sleep=lambda _: None)["power"], "on")
        device.set_status.assert_called_once_with(True, switch=1)

    def test_wrong_dp_never_writes_and_retries_are_bounded(self):
        device = Mock()
        device.status.return_value = {"dps": {"1": 42}}
        factory = Mock(return_value=device)
        with self.assertRaises(RuntimeError):
            control(ITEM, "off", factory, sleep=lambda _: None)
        self.assertEqual(factory.call_count, 3)
        device.set_status.assert_not_called()

    def test_unverified_write_fails(self):
        device = Mock()
        device.status.return_value = {"dps": {"1": False}}
        with self.assertRaises(RuntimeError):
            control(ITEM, "on", Mock(return_value=device), sleep=lambda _: None)

    def test_private_config_required(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "devices.json"
            path.write_text(json.dumps({"monitor-plug": ITEM}))
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                load_config(path, "monitor-plug")
            path.chmod(0o600)
            self.assertEqual(load_config(path, "monitor-plug"), ITEM)

    def test_import_wizard_keeps_key_out_of_output_contract(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "wizard.json"
            target = Path(folder) / "devices.json"
            source.write_text(json.dumps([{"name": "모니터 96", "id": ITEM["id"],
                                           "key": ITEM["local_key"]}]))
            source.chmod(0o600)
            import_wizard(source, target, "모니터 96", "monitor-plug",
                          ITEM["ip"], ITEM["version"], 1)
            self.assertEqual(load_config(target, "monitor-plug"), ITEM | {"switch_dp": 1})
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_diagnose_reports_unreachable_without_device_protocol(self):
        connector = Mock(side_effect=OSError(113, "unreachable"))
        factory = Mock()
        self.assertEqual(diagnose(ITEM, factory, connector)["tcp_6668"], "no-route")
        factory.assert_not_called()

    def test_diagnose_finds_version_and_boolean_dp(self):
        connection = Mock()
        bad = Mock()
        bad.status.return_value = {"Error": "bad version"}
        good = Mock()
        good.status.return_value = {"dps": {"1": True, "9": 23}}
        factory = Mock(side_effect=[bad, good])
        result = diagnose(ITEM, factory, Mock(return_value=connection))
        self.assertEqual(result, {"tcp_6668": "open", "version": 3.5,
                                  "boolean_dps": [1]})
        connection.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
