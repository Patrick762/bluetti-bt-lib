import asyncio
import logging
import async_timeout
from typing import Any, Callable, List, cast
from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    close_stale_connections_by_address,
    establish_connection,
)

from .encryption import BluettiEncryption, Message, MessageType, AES_BLOCK_SIZE
from ..base_devices import BluettiDevice
from ..const import NOTIFY_UUID, WRITE_UUID
from ..registers import ReadableRegisters, DeviceRegister
from ..utils.privacy import mac_loggable


class DeviceReaderConfig:
    def __init__(
        self,
        timeout: int = 60,
        use_encryption: bool = False,
        persistent_connection: bool = False,
    ):
        self.timeout = timeout
        self.use_encryption = use_encryption
        self.persistent_connection = persistent_connection
        """Keep the connection open between reads.

        The powerstation accepts only one connection, so the Bluetti app
        can not connect over bluetooth while it is kept.
        """


class DeviceReader:
    def __init__(
        self,
        mac: str,
        bluetti_device: BluettiDevice,
        future_builder_method: Callable[[], asyncio.Future[Any]],
        config: DeviceReaderConfig = DeviceReaderConfig(),
        lock: asyncio.Lock = asyncio.Lock(),
        ble_client: BleakClient | None = None,
    ):
        self.mac = mac
        self.bluetti_device = bluetti_device
        self.create_future = future_builder_method
        self.config = config
        self.polling_lock = lock

        self.ble_client = ble_client
        """Used for unittests"""

        self.logger = logging.getLogger(
            f"{__name__}.{mac_loggable(mac).replace(':', '_')}"
        )

        self.device = None
        self.client = None

        self.has_notifier = False
        self.current_registers = None
        self.notify_response = bytearray()
        self.notify_future: asyncio.Future[Any] | None = None
        self.encryption = BluettiEncryption()
        self.encrypted_buffer = bytearray()
        self.command_errors = 0

    async def read(
        self, only_registers: List[ReadableRegisters] | None = None, raw: bool = False
    ) -> dict | None:

        registers = self.bluetti_device.get_polling_registers()
        pack_registers = self.bluetti_device.get_pack_polling_registers()

        if only_registers is not None:
            registers = only_registers
            pack_registers = []

        parsed_data: dict = {}

        self.logger.debug("Reading device registers")

        async with self.polling_lock:
            keep_connection = False

            try:
                async with async_timeout.timeout(self.config.timeout):
                    # Only a persistent connection is still open at this point
                    reused = self.client is not None and self.client.is_connected

                    if reused:
                        self.logger.debug("Reusing connection")
                    elif not await self._connect():
                        return None

                    parsed_data = await self._read_registers(
                        registers, pack_registers, raw
                    )

                    if reused and self.command_errors > 0:
                        # The kept connection stopped answering, try once on a new one
                        self.logger.debug("Kept connection failed, reconnecting")
                        if not await self._connect():
                            return None
                        parsed_data = await self._read_registers(
                            registers, pack_registers, raw
                        )

                    keep_connection = (
                        self.config.persistent_connection and self.command_errors == 0
                    )

            except TimeoutError:
                self.logger.warning("Timeout")
                return None
            except BleakError as err:
                self.logger.warning("Bleak error: %s", err)
                return None
            except BaseException as err:
                self.logger.warning("Unknown error %s", err)
                return None
            finally:
                if not keep_connection:
                    await self._disconnect()

            # Check if dict is empty
            if not parsed_data:
                return None

            return parsed_data

    async def disconnect(self):
        """Close a persistent connection. The next read opens a new one."""
        async with self.polling_lock:
            await self._disconnect()

    async def _connect(self) -> bool:
        """Open a new connection. Returns False if the device was not found."""
        await self._disconnect()

        self.logger.debug("Searching for device")

        if self.ble_client:
            self.device = None
        else:
            if self.config.persistent_connection:
                # A connection kept by a previous process (e.g. before a restart)
                # stops the device from advertising, so it would not be found
                await close_stale_connections_by_address(self.mac)

            self.device = await BleakScanner.find_device_by_address(self.mac, timeout=5)

            if self.device is None:
                self.logger.error("Device not found")
                return False

        self.logger.debug("Connecting to device")

        if self.ble_client:
            self.client = self.ble_client
            if not self.client.is_connected:
                await self.client.connect()
        else:
            self.client = await establish_connection(
                BleakClientWithServiceCache,
                self.device,
                self.device.name or "Unknown Device",
                max_attempts=10,
            )

        self.logger.debug("Connected to device")

        await self.client.start_notify(NOTIFY_UUID, self._notification_handler)
        self.has_notifier = True

        self.logger.debug("Notification handler setup complete")

        while self.config.use_encryption and not self.encryption.is_ready_for_commands:
            await asyncio.sleep(5)
            self.logger.debug("Encryption handshake not finished yet")

        return True

    async def _disconnect(self):
        if self.client is not None:
            if self.has_notifier:
                try:
                    await self.client.stop_notify(NOTIFY_UUID)
                    self.logger.debug("Stopped notifier")
                except Exception:
                    # Ignore errors here
                    pass
            try:
                await self.client.disconnect()
                self.logger.debug("Disconnected from device")
            except Exception as err:
                self.logger.debug("Error while disconnecting: %s", err)

        self.has_notifier = False
        self.client = None

        # Reset Encryption keys
        self.encryption.reset()
        self.encrypted_buffer.clear()

    async def _read_registers(
        self,
        registers: List[ReadableRegisters],
        pack_registers: List[ReadableRegisters],
        raw: bool,
    ) -> dict:
        parsed_data: dict = {}
        self.command_errors = 0

        for register in registers:
            body = register.parse_response(await self._async_send_command(register))

            self.logger.debug("Raw data: %s", body)

            if raw:
                d = {}
                d[register.starting_address] = body
                parsed_data.update(d)
                continue

            parsed = self.bluetti_device.parse(register.starting_address, body)

            self.logger.debug("Parsed data: %s", parsed)

            parsed_data.update(parsed)

        for pack in range(1, self.bluetti_device.max_packs + 1):
            body = register.parse_response(
                await self._async_send_command(
                    self.bluetti_device.get_pack_selector(pack),
                )
            )

            # We need to wait for the powerstation to populate all registers
            await asyncio.sleep(3)

            for register in pack_registers:
                body = register.parse_response(await self._async_send_command(register))

                self.logger.debug("Raw data: %s", body)

                if raw:
                    d = {}
                    d[register.starting_address] = body
                    parsed_data.update(d)
                    continue

                parsed = self.bluetti_device.parse(
                    register.starting_address,
                    body,
                    pack_num=pack,
                )

                self.logger.debug("Parsed data: %s", parsed)

                parsed_data.update(parsed)

        return parsed_data

    async def _async_send_command(self, registers: DeviceRegister) -> bytes:
        """Send command and return response"""
        self.current_registers = registers
        self.notify_response = bytearray()
        self.notify_future = self.create_future()
        self.encrypted_buffer.clear()

        command_bytes = bytes(registers)

        # Encrypt command
        if self.config.use_encryption is True:
            if not self.encryption.is_ready_for_commands:
                self.command_errors += 1
                return bytes()
            command_bytes = self.encryption.aes_encrypt(
                command_bytes, self.encryption.secure_aes_key, None
            )

        try:
            # Make request
            await self.client.write_gatt_char(WRITE_UUID, command_bytes)

            self.logger.debug("Request sent (%s)", registers)

            # Wait for response
            res = await asyncio.wait_for(self.notify_future, timeout=5)

            self.logger.debug("Got response")

            return cast(bytes, res)
        except Exception:
            self.logger.warning("Error while reading data")

        self.command_errors += 1
        return bytes()

    def _calculate_expected_encrypted_length(self, buffer: bytearray) -> int | None:
        """Calculate expected total length of an encrypted message."""
        if len(buffer) < 2:
            return None

        data_len = (buffer[0] << 8) + buffer[1]

        key, iv = self.encryption.getKeyIv()
        if iv is None:
            header_size = 6
        else:
            header_size = 2

        padded_len = (
            (data_len + AES_BLOCK_SIZE - 1) // AES_BLOCK_SIZE
        ) * AES_BLOCK_SIZE

        return header_size + padded_len

    async def _notification_handler(self, _: int, data: bytearray):
        """Handle bt data."""
        self.logger.debug("Got new data (%d bytes)", len(data))

        if self.config.use_encryption is True:
            message = Message(data)

            if message.is_pre_key_exchange:
                message.verify_checksum()

                if message.type == MessageType.CHALLENGE:
                    challenge_response = self.encryption.msg_challenge(message)
                    await self.client.write_gatt_char(WRITE_UUID, challenge_response)
                    return

                if message.type == MessageType.CHALLENGE_ACCEPTED:
                    self.logger.debug("Challenge accepted")
                    return

                return

            if self.encryption.unsecure_aes_key is None:
                self.logger.error(
                    "Received encrypted message before key initialization"
                )
                return

            self.encrypted_buffer.extend(data)

            expected_len = self._calculate_expected_encrypted_length(
                self.encrypted_buffer
            )

            if expected_len is None:
                return

            if len(self.encrypted_buffer) < expected_len:
                self.logger.debug(
                    "Buffering fragment: %d/%d bytes",
                    len(self.encrypted_buffer),
                    expected_len,
                )
                return

            complete_message = bytes(self.encrypted_buffer[:expected_len])

            if len(self.encrypted_buffer) > expected_len:
                self.encrypted_buffer = self.encrypted_buffer[expected_len:]
            else:
                self.encrypted_buffer.clear()

            key, iv = self.encryption.getKeyIv()

            try:
                decrypted = Message(
                    self.encryption.aes_decrypt(complete_message, key, iv)
                )
            except ValueError as e:
                self.logger.error("Decryption failed: %s", e)
                self.encrypted_buffer.clear()
                return

            if decrypted.is_pre_key_exchange:
                decrypted.verify_checksum()

                if decrypted.type == MessageType.PEER_PUBKEY:
                    peer_pubkey_response = self.encryption.msg_peer_pubkey(decrypted)
                    await self.client.write_gatt_char(WRITE_UUID, peer_pubkey_response)
                    return

                if decrypted.type == MessageType.PUBKEY_ACCEPTED:
                    self.encryption.msg_key_accepted(decrypted)
                    return

            # Handle as message
            data = decrypted.buffer

        # Save data
        self.notify_response.extend(data)

        if self.notify_future is None or self.notify_future.done():
            return

        self.notify_future.set_result(self.notify_response)
