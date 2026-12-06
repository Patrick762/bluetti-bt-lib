import asyncio
import unittest

from bluetti_bt_lib.base_devices import BaseDeviceV1
from bluetti_bt_lib import DeviceReader, DeviceReaderConfig
from bluetti_bt_lib.fields import FieldName
from bluetti_bt_lib.utils.bleak_client_mock import ClientMockNoEncryption


class TestDeviceReader(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName="runTest"):
        super().__init__(methodName)
        self.ble_mock = ClientMockNoEncryption()

        # Device type
        self.ble_mock.add_r_str(10, "AC300", 6)
        # Serial
        self.ble_mock.add_r_sn(17, 2300000000000)
        # DC input power
        self.ble_mock.add_r_int(36, 10)
        # AC input power
        self.ble_mock.add_r_int(37, 8)
        # AC output power
        self.ble_mock.add_r_int(38, 9)
        # AC output power
        self.ble_mock.add_r_int(39, 7)
        # SOC
        self.ble_mock.add_r_int(43, 78)

    async def test_read_all_correct(self):
        device = BaseDeviceV1()
        reader = DeviceReader(
            "00:11:00:11:00:11",
            device,
            asyncio.Future,
            ble_client=self.ble_mock,
        )

        data = await reader.read()

        self.assertEqual(data.get(FieldName.DEVICE_TYPE.value), "AC300")
        self.assertEqual(data.get(FieldName.DEVICE_SN.value), 2300000000000)
        self.assertEqual(data.get(FieldName.DC_INPUT_POWER.value), 10)
        self.assertEqual(data.get(FieldName.AC_INPUT_POWER.value), 8)
        self.assertEqual(data.get(FieldName.AC_OUTPUT_POWER.value), 9)
        self.assertEqual(data.get(FieldName.DC_OUTPUT_POWER.value), 7)
        self.assertEqual(data.get(FieldName.BATTERY_SOC.value), 78)

    async def test_read_soc_wrong(self):
        # SOC
        self.ble_mock.add_r_int(43, 1234)

        device = BaseDeviceV1()
        reader = DeviceReader(
            "00:11:00:11:00:11",
            device,
            asyncio.Future,
            ble_client=self.ble_mock,
        )

        data = await reader.read()

        self.assertIsNone(data.get(FieldName.BATTERY_SOC.value))

    def _persistent_reader(self):
        return DeviceReader(
            "00:11:00:11:00:11",
            BaseDeviceV1(),
            asyncio.Future,
            DeviceReaderConfig(persistent_connection=True),
            ble_client=self.ble_mock,
        )

    async def test_non_persistent_disconnects_after_each_read(self):
        reader = DeviceReader(
            "00:11:00:11:00:11",
            BaseDeviceV1(),
            asyncio.Future,
            DeviceReaderConfig(persistent_connection=False),
            ble_client=self.ble_mock,
        )

        await reader.read()
        await reader.read()

        self.assertEqual(self.ble_mock.connect_count, 2)
        self.assertEqual(self.ble_mock.disconnect_count, 2)
        self.assertFalse(self.ble_mock.is_connected)

    async def test_persistent_keeps_connection(self):
        reader = self._persistent_reader()

        first = await reader.read()
        self.ble_mock.add_r_int(43, 77)
        second = await reader.read()

        self.assertEqual(first.get(FieldName.BATTERY_SOC.value), 78)
        self.assertEqual(second.get(FieldName.BATTERY_SOC.value), 77)
        self.assertEqual(self.ble_mock.connect_count, 1)
        self.assertEqual(self.ble_mock.disconnect_count, 0)
        self.assertTrue(self.ble_mock.is_connected)

        await reader.disconnect()

        self.assertEqual(self.ble_mock.disconnect_count, 1)
        self.assertFalse(self.ble_mock.is_connected)

    async def test_persistent_reconnects_after_connection_loss(self):
        reader = self._persistent_reader()

        await reader.read()
        # Connection dropped by the device
        self.ble_mock.is_connected = False
        data = await reader.read()

        self.assertEqual(data.get(FieldName.BATTERY_SOC.value), 78)
        self.assertEqual(self.ble_mock.connect_count, 2)
        self.assertTrue(self.ble_mock.is_connected)

    async def test_persistent_closes_after_failed_read(self):
        reader = self._persistent_reader()

        # A failed read closes the connection
        self.ble_mock.fail_writes = 1
        await reader.read()

        self.assertEqual(self.ble_mock.connect_count, 1)
        self.assertEqual(self.ble_mock.disconnect_count, 1)
        self.assertFalse(self.ble_mock.is_connected)

        data = await reader.read()

        self.assertEqual(data.get(FieldName.BATTERY_SOC.value), 78)
        self.assertEqual(self.ble_mock.connect_count, 2)
        self.assertTrue(self.ble_mock.is_connected)

    async def test_persistent_closes_silent_session(self):
        reader = DeviceReader(
            "00:11:00:11:00:11",
            BaseDeviceV1(),
            asyncio.Future,
            DeviceReaderConfig(timeout=1, persistent_connection=True),
            ble_client=self.ble_mock,
        )

        await reader.read()
        # Device stops answering on the kept connection
        self.ble_mock.silent = True
        self.assertIsNone(await reader.read())
        self.assertFalse(self.ble_mock.is_connected)

        self.ble_mock.silent = False
        data = await reader.read()

        self.assertEqual(data.get(FieldName.BATTERY_SOC.value), 78)
        self.assertEqual(self.ble_mock.connect_count, 2)
