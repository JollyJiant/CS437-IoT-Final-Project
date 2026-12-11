import asyncio
import sqlite3
import struct
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from bleak import (
    AdvertisementData,
    BLEDevice,
    BleakClient,
    BleakGATTCharacteristic,
    BleakScanner,
)
from bleak.exc import BleakError


NODE_IDS = ("IMU_NODE_0", "IMU_NODE_1")
CHARACTERISTIC_UUID = "05ef3990-a968-4b05-81b0-550f9a8a1344"
CONTROL_CHARACTERISTIC_UUID = "b4ca5883-0b7f-4f90-bd7d-9f876d85c821"
NOTIFICATION_TIMEOUT_SECONDS = 3
PACKET_FORMAT = "<HH3f3f3f"
RECONNECT_DELAY_SECONDS = 2

StatusCallback = Callable[[str, str], None]
Vector3 = tuple[float, float, float]
BatchCallback = Callable[[str, str, int, int, Vector3, Vector3, Vector3], None]


def first_sample_imu(
    samples: list[tuple],
) -> tuple[int, int, Vector3, Vector3, Vector3] | None:
    if not samples:
        return None

    first_sample = samples[0]
    return (
        first_sample[0],
        first_sample[1],
        (first_sample[2], first_sample[3], first_sample[4]),
        (first_sample[5], first_sample[6], first_sample[7]),
        (first_sample[8], first_sample[9], first_sample[10]),
    )


async def main(
    on_status: StatusCallback | None = None,
    on_batch: BatchCallback | None = None,
    stop_event: threading.Event | None = None,
    session_id: str | None = None,
) -> None:
    logical_session_id = session_id or str(uuid.uuid4())
    db = sqlite3.connect("db_files/posture.db")

    def stop_requested() -> bool:
        return stop_event is not None and stop_event.is_set()

    if stop_requested():
        db.close()
        return

    latest_devices: dict[str, BLEDevice] = {}
    device_available = {node_id: asyncio.Event() for node_id in NODE_IDS}

    def on_advertisement(
        device: BLEDevice, advertisement_data: AdvertisementData
    ) -> None:
        node_id = advertisement_data.local_name or device.name
        if node_id in device_available:
            latest_devices[node_id] = device
            device_available[node_id].set()

    def publish_status(node_id: str, message: str) -> None:
        print(f"{node_id}: {message}")
        if on_status is not None:
            on_status(node_id, message)

    async def run_node(node_id: str) -> None:
        notification_received = asyncio.Event()

        while not stop_requested():
            publish_status(node_id, f"Waiting for {node_id}...")
            while not stop_requested() and not device_available[node_id].is_set():
                try:
                    await asyncio.wait_for(
                        device_available[node_id].wait(), timeout=0.25
                    )
                except TimeoutError:
                    continue
            if stop_requested():
                return

            device = latest_devices[node_id]
            device_available[node_id].clear()
            notification_received.clear()
            database_error: sqlite3.Error | None = None

            try:
                publish_status(node_id, f"Connecting to {node_id}...")
                async with BleakClient(device) as client:
                    if stop_requested():
                        return

                    print(f"Connected to {node_id} ({device.address})")
                    print(f"Session ID: {logical_session_id}")

                    def on_notification(
                        sender: BleakGATTCharacteristic, data: bytearray
                    ) -> None:
                        nonlocal database_error

                        notification_received.set()
                        received_at = datetime.now(UTC)

                        samples = list(struct.iter_unpack(PACKET_FORMAT, data))
                        if not samples:
                            return
                        last_sample_id = samples[-1][1]
                        last_sample_timestamp = received_at

                        rows = []
                        for values in samples:
                            (
                                batch_id,
                                sample_id,
                                accel_x,
                                accel_y,
                                accel_z,
                                gyro_x,
                                gyro_y,
                                gyro_z,
                                mag_x,
                                mag_y,
                                mag_z,
                            ) = values
                            sample_estimated_timestamp = last_sample_timestamp - timedelta(
                                milliseconds=100 * (last_sample_id - sample_id)
                            )
                            rows.append(
                                (
                                    node_id,
                                    logical_session_id,
                                    sample_id,
                                    sample_estimated_timestamp.isoformat(
                                        timespec="milliseconds"
                                    ),
                                    accel_x,
                                    accel_y,
                                    accel_z,
                                    gyro_x,
                                    gyro_y,
                                    gyro_z,
                                    mag_x,
                                    mag_y,
                                    mag_z,
                                )
                            )

                        print(
                            f"END BATCH #{batch_id} for {node_id} "
                            f"with session ID {logical_session_id}"
                        )
                        try:
                            with db:
                                statement = (
                                    "INSERT INTO imu_samples "
                                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)"
                                )
                                db.executemany(statement, rows)
                        except sqlite3.Error as error:
                            database_error = error
                            return

                        first_sample = first_sample_imu(samples)
                        if on_batch is not None and first_sample is not None:
                            batch_id, sample_id, accel, gyro, mag = first_sample
                            on_batch(
                                node_id,
                                logical_session_id,
                                batch_id,
                                sample_id,
                                accel,
                                gyro,
                                mag,
                            )

                    await client.start_notify(CHARACTERISTIC_UUID, on_notification)
                    await client.write_gatt_char(
                        CONTROL_CHARACTERISTIC_UUID, b"READY", response=True
                    )
                    publish_status(node_id, "Connected; waiting for IMU data.")

                    while not stop_requested():
                        try:
                            await asyncio.wait_for(
                                notification_received.wait(),
                                timeout=NOTIFICATION_TIMEOUT_SECONDS,
                            )
                        except TimeoutError:
                            if stop_requested():
                                break
                            message = (
                                "No notifications received after "
                                f"{NOTIFICATION_TIMEOUT_SECONDS} seconds"
                            )
                            publish_status(node_id, message)
                            break

                        notification_received.clear()
                        if database_error is not None:
                            raise database_error

            except (BleakError, OSError, EOFError) as error:
                publish_status(node_id, f"BLE connection error: {error!r}")

            if stop_requested():
                return

            publish_status(node_id, "Retrying connection...")
            await asyncio.sleep(RECONNECT_DELAY_SECONDS)

    try:
        async with BleakScanner(detection_callback=on_advertisement):
            tasks = [asyncio.create_task(run_node(node_id)) for node_id in NODE_IDS]
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Disconnected.")
