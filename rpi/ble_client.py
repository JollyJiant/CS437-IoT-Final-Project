import asyncio
import sqlite3
import struct
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from bleak import BleakClient, BleakGATTCharacteristic, BleakScanner
from bleak.exc import BleakError

address = "C4:9E:7E:18:A6:A1"
CHARACTERISTIC_UUID = "05ef3990-a968-4b05-81b0-550f9a8a1344"
CONTROL_CHARACTERISTIC_UUID = "b4ca5883-0b7f-4f90-bd7d-9f876d85c821"
NOTIFICATION_TIMEOUT_SECONDS = 3
PACKET_FORMAT = "<HH3f3f3f"

StatusCallback = Callable[[str], None]
Vector3 = tuple[float, float, float]
BatchCallback = Callable[[str, int, int, Vector3, Vector3, Vector3], None]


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
    device_address: str = address,
    on_status: StatusCallback | None = None,
    on_batch: BatchCallback | None = None,
    stop_event: threading.Event | None = None,
    session_id: str | None = None,
) -> None:
    logical_session_id = session_id or str(uuid.uuid4())
    db = sqlite3.connect("db_files/posture.db")
    try:
        while stop_event is None or not stop_event.is_set():
            notification_received = asyncio.Event()

            try:
                device = await BleakScanner.find_device_by_address(device_address, timeout=5)
                if stop_event is not None and stop_event.is_set():
                    break
                if device is None:
                    raise BleakError(f"BLE device not found: {device_address}")
                async with BleakClient(device_address) as client:
                    if stop_event is not None and stop_event.is_set():
                        break
                    device_id = device.name
                    database_error: sqlite3.Error | None = None

                    print(f"Connected to {device_address}")
                    print(f"Device ID: {device_id}")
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
                                    device_id,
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
                            f"END BATCH #{batch_id} for {device_id} "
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
                                logical_session_id,
                                batch_id,
                                sample_id,
                                accel,
                                gyro,
                                mag,
                            )

                    await client.start_notify(CHARACTERISTIC_UUID, on_notification)
                    print("Subscribed to notifications")

                    await client.write_gatt_char(
                        CONTROL_CHARACTERISTIC_UUID, b"READY", response=True
                    )
                    if on_status is not None:
                        on_status("Connected; waiting for IMU data.")

                    while stop_event is None or not stop_event.is_set():
                        try:
                            await asyncio.wait_for(
                                notification_received.wait(),
                                timeout=NOTIFICATION_TIMEOUT_SECONDS,
                            )
                        except TimeoutError:
                            if stop_event is not None and stop_event.is_set():
                                break
                            message = (
                                "No notifications received after "
                                f"{NOTIFICATION_TIMEOUT_SECONDS} seconds"
                            )
                            print(message)
                            if on_status is not None:
                                on_status(message)
                            break

                        notification_received.clear()
                        if database_error is not None:
                            raise database_error

            except (BleakError, OSError, EOFError) as error:
                print(f"BLE connection error: {error!r}")
                if on_status is not None:
                    on_status(f"BLE connection error: {error!r}")

            if stop_event is not None and stop_event.is_set():
                break

            print("Retrying connection in 2 seconds...")
            if on_status is not None:
                on_status("Retrying connection in 2 seconds...")
            await asyncio.sleep(2)
    finally:
        db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Disconnected.")
