import json
import logging
import os
import secrets
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from time import monotonic, sleep

from bgapi.bglib import BGLib
from bgapi.serialconnector import SerialConnector
from utils.config_loader import load_effective_config

log = logging.getLogger(__name__)

ADV_INTERVAL_UNIT_MS = Decimal("0.625")
CONN_INTERVAL_UNIT_MS = Decimal("1.25")
PAWR_INTERVAL_UNIT_MS = Decimal("1.25")
CONN_SUPERVISION_TIMEOUT_UNIT_MS = Decimal("10")
ADV_DURATION_UNIT_MS = Decimal("10")
ADV_INTERVAL_MIN_UNITS = 0x20
ADV_INTERVAL_MAX_UNITS = 0xFFFFFF
CONN_INTERVAL_MIN_UNITS = 0x0006
CONN_INTERVAL_MAX_UNITS = 0x0C80
PAWR_INTERVAL_MIN_UNITS = 0x0006
PAWR_INTERVAL_MAX_UNITS = 0xFFFF
CONN_TIMEOUT_MIN_UNITS = 0x000A
CONN_TIMEOUT_MAX_UNITS = 0x0C80
PHY_1M = 0x1
PHY_2M = 0x2
PHY_CODED = 0x4
PHY_1M_AND_CODED = PHY_1M | PHY_CODED
PHY_ANY = 0xFF
RETRYABLE_STARTUP_EXIT_CODE = 6


class BGAPIEventTimeoutError(RuntimeError):
    def __init__(self,
                 event_class,
                 event_name,
                 max_time,
                 event_timeout,
                 seen_events=None):
        self.event_class = event_class
        self.event_name = event_name
        self.max_time = max_time
        self.event_timeout = event_timeout
        self.seen_events = seen_events or []

        message = (
            f"Matching BGAPI event '{event_class}.{event_name}' not found.\n"
            f"Waited max_time={max_time}s (poll timeout={event_timeout}s).\n"
            f"Seen events during wait: {self._format_seen()}"
        )
        super().__init__(message)

    def _format_seen(self):
        if not self.seen_events:
            return "None"
        seen = []
        for evt in self.seen_events:
            event_name = f"{evt._class_name}.{evt._msg_name}"
            if evt._class_name == "connection" and evt._msg_name == "phy_status":
                event_name += (
                    f"(connection={getattr(evt, 'connection', None)}, "
                    f"phy={getattr(evt, 'phy', None)})"
                )
            elif evt._class_name == "connection" and evt._msg_name == "remote_used_features":
                features = getattr(evt, "features", None)
                if isinstance(features, (bytes, bytearray, memoryview)):
                    features = bytes(features).hex()
                else:
                    features = repr(features)
                event_name += (
                    f"(connection={getattr(evt, 'connection', None)}, "
                    f"features={features})"
                )
            seen.append(event_name)
        return ", ".join(seen)


class RetryableDeviceStartupError(RuntimeError):
    """A BLE device did not complete its required startup handshake."""

    def __init__(self, event_timeout: BGAPIEventTimeoutError, attempts: int):
        self.event_timeout = event_timeout
        self.attempts = attempts
        super().__init__(
            f"BLE device did not report system.{event_timeout.event_name} after "
            f"{attempts} attempt(s); retrying this pytest job is allowed."
        )


def is_retryable_startup_event_timeout(error: BaseException) -> bool:
    """Return whether a missing BLE startup event permits a whole-job retry."""

    return (
        isinstance(error, BGAPIEventTimeoutError)
        and error.event_class == "system"
        and error.event_name in {"boot", "awake"}
    )


@dataclass
class AdvertiserConfig:
    set: int = -1
    min_interval: int = 100
    max_interval: int = 200
    interval: int | None = None
    payload: int = 20
    phy: str | int = "1m"
    primary_phy: str | int | None = None
    secondary_phy: str | int | None = None
    tx_power: int | float = 0
    duration: int = 0
    max_events: int = 0


@dataclass
class ScannerConfig:
    window: int = 50
    interval: int = 100
    phy: str | int = "1m"


@dataclass
class ConnectionParameters:
    min_interval: int | None = None
    max_interval: int | None = None
    interval: int | None = 15
    latency: int = 0
    timeout: int = 100
    min_ce_lenght: int = 0
    max_ce_lenght: int = 0xffff
    rx_payload_length :int = 0
    tx_payload_length :int = 0
    tx_power: int | float = 0
    phy : int = 0


@dataclass
class PAWRConfig:
    interval: int = 1000
    rx_payload_length: int = 0
    num_subevents: int = 0
    subevent_interval: int = 0
    response_slot_delay: int = 0
    response_slot_spacing: int = 0
    response_slots: int = 0


def _decimal_ms(value) -> Decimal:
    return Decimal(str(value))


def bgapi_units_from_ms(milliseconds, unit_ms: Decimal) -> int:
    units = (_decimal_ms(milliseconds) / unit_ms).to_integral_value(rounding=ROUND_HALF_UP)
    actual_ms = Decimal(units) * unit_ms
    requested_ms = _decimal_ms(milliseconds)
    if actual_ms != requested_ms:
        log.warning(
            "Requested %sms cannot be represented exactly with %sms BGAPI units. Using %sms instead.",
            requested_ms,
            unit_ms,
            actual_ms,
        )
    return int(units)


def ms_from_bgapi_units(units: int, unit_ms: Decimal) -> Decimal:
    return Decimal(units) * unit_ms


def _json_number_from_decimal(value: Decimal) -> int | float:
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def advertising_units_from_ms(milliseconds) -> int:
    return bgapi_units_from_ms(milliseconds, ADV_INTERVAL_UNIT_MS)


def advertising_ms_from_units(units: int) -> Decimal:
    return ms_from_bgapi_units(units, ADV_INTERVAL_UNIT_MS)


def connection_units_from_ms(milliseconds) -> int:
    return bgapi_units_from_ms(milliseconds, CONN_INTERVAL_UNIT_MS)


def pawr_interval_units_from_ms(milliseconds) -> int:
    """Convert a PAwR periodic interval in milliseconds to BGAPI units."""
    units = bgapi_units_from_ms(milliseconds, PAWR_INTERVAL_UNIT_MS)
    if units < PAWR_INTERVAL_MIN_UNITS:
        raise ValueError(
            f"PAwR interval must be >= 7.5 ms, got {milliseconds!r} ms"
        )
    if units > PAWR_INTERVAL_MAX_UNITS:
        raise ValueError("PAwR interval exceeds BGAPI range")
    return units


def pawr_interval_ms_from_units(units: int) -> Decimal:
    return ms_from_bgapi_units(units, PAWR_INTERVAL_UNIT_MS)


def start_pawr_advertising(dev, advertising_set: int, config: PAWRConfig, *, flags=0):
    """Start PAwR using its configured periodic interval and BGAPI units."""
    interval = pawr_interval_units_from_ms(config.interval)
    return dev.bt.pawr_advertiser.start(
        advertising_set,
        interval,
        interval,
        flags,
        config.num_subevents,
        config.subevent_interval,
        config.response_slot_delay,
        config.response_slot_spacing,
        config.response_slots,
    )


def connection_ms_from_units(units: int) -> Decimal:
    return ms_from_bgapi_units(units, CONN_INTERVAL_UNIT_MS)


def advertising_duration_units_from_ms(milliseconds: int | float | Decimal) -> int:
    return int((_decimal_ms(milliseconds) / ADV_DURATION_UNIT_MS).to_integral_value(rounding=ROUND_HALF_UP))


def advertising_duration_ms_from_units(units: int) -> Decimal:
    return ms_from_bgapi_units(units, ADV_DURATION_UNIT_MS)


def advertising_tx_power_from_dbm(value: int | float | Decimal) -> int:
    return int((Decimal(str(value)) * Decimal("10")).to_integral_value(rounding=ROUND_HALF_UP))


def connection_tx_power_from_dbm(value: int | float | Decimal) -> int:
    return int(Decimal(str(value)).to_integral_value(rounding=ROUND_HALF_UP))


def advertising_phy_from_str(value: str | int) -> int:
    if isinstance(value, int):
        return value

    normalized = value.strip().lower().replace(" ", "")
    phy_map = {
        "1m": PHY_1M,
        "2m": PHY_2M,
        "coded": PHY_CODED,
    }
    try:
        return phy_map[normalized]
    except KeyError as exc:
        raise ValueError(f"Unsupported advertiser phy: {value!r}") from exc


def advertising_phy_to_str(phy: str | int) -> str:
    phy = advertising_phy_from_str(phy)
    phy_map = {
        PHY_1M: "1M",
        PHY_2M: "2M",
        PHY_CODED: "Coded",
        PHY_1M_AND_CODED: "1M+Coded",
    }
    return phy_map.get(phy, str(phy))


def scanner_phy_from_str(value: str | int) -> int:
    if isinstance(value, str) and value.strip().lower().replace(" ", "") == "any":
        return PHY_1M_AND_CODED

    phy = advertising_phy_from_str(value)
    if phy == PHY_2M:
        raise ValueError(
            "Scanning is not supported on the 2M PHY. "
            "Regenerate the test configuration so scanner.phy uses a valid discovery PHY."
        )
    return phy


def primary_advertising_phy(phy: str | int) -> int:
    phy = advertising_phy_from_str(phy)
    if phy == PHY_2M:
        raise ValueError("2M is not valid as an advertising primary PHY")
    return phy


def secondary_advertising_phy(phy: str | int) -> int:
    return advertising_phy_from_str(phy)


def connection_open_phy(phy: str | int) -> int:
    phy = advertising_phy_from_str(phy)
    if phy == PHY_2M:
        return PHY_1M
    return phy


def discovery_scan_phy_for_advertiser(phy: str | int) -> int:
    phy = primary_advertising_phy(phy)
    if phy == PHY_CODED:
        return PHY_1M_AND_CODED
    return PHY_1M


def random_payload_bytes(payload_length: int) -> bytes:
    if payload_length < 0:
        raise ValueError(f"payload_length must be >= 0, got {payload_length}")
    return secrets.token_bytes(payload_length)


def normalize_advertiser_config(config: AdvertiserConfig) -> AdvertiserConfig:
    interval_ms = config.interval
    min_interval_ms = interval_ms if interval_ms is not None else config.min_interval
    max_interval_ms = interval_ms if interval_ms is not None else config.max_interval
    config.min_interval = advertising_units_from_ms(min_interval_ms)
    config.max_interval = advertising_units_from_ms(max_interval_ms)
    if config.min_interval < ADV_INTERVAL_MIN_UNITS:
        raise ValueError(f"Advertising min_interval must be >= 20 ms, got {min_interval_ms!r} ms")
    if config.max_interval < ADV_INTERVAL_MIN_UNITS:
        raise ValueError(f"Advertising max_interval must be >= 20 ms, got {max_interval_ms!r} ms")
    if config.min_interval > ADV_INTERVAL_MAX_UNITS or config.max_interval > ADV_INTERVAL_MAX_UNITS:
        raise ValueError("Advertising interval exceeds BGAPI range")
    if config.max_interval < config.min_interval:
        raise ValueError(
            f"Advertising max_interval must be >= min_interval, got {max_interval_ms!r} ms < {min_interval_ms!r} ms"
        )
    legacy_phy = advertising_phy_from_str(config.phy)
    config.secondary_phy = secondary_advertising_phy(
        config.secondary_phy if config.secondary_phy is not None else legacy_phy
    )
    default_primary_phy = PHY_1M if config.secondary_phy == PHY_2M else config.secondary_phy
    config.primary_phy = primary_advertising_phy(
        config.primary_phy if config.primary_phy is not None else default_primary_phy
    )
    config.phy = config.secondary_phy
    config.tx_power = advertising_tx_power_from_dbm(config.tx_power)
    if config.duration < 0:
        raise ValueError(f"Advertising duration must be >= 0, got {config.duration}")
    if config.duration > 0:
        config.duration = advertising_duration_units_from_ms(config.duration)
    config.payload = random_payload_bytes(config.payload)
    return config


def normalize_scanner_config(config: ScannerConfig) -> ScannerConfig:
    config.interval = advertising_units_from_ms(config.interval)
    config.window = advertising_units_from_ms(config.window)
    config.phy = scanner_phy_from_str(config.phy)
    return config


def normalize_connection_parameters(params: ConnectionParameters) -> ConnectionParameters:
    interval_ms = params.interval
    min_interval_ms = interval_ms if interval_ms is not None else params.min_interval
    max_interval_ms = interval_ms if interval_ms is not None else params.max_interval
    params.min_interval = connection_units_from_ms(min_interval_ms)
    params.max_interval = connection_units_from_ms(max_interval_ms)
    if params.min_interval < CONN_INTERVAL_MIN_UNITS:
        raise ValueError(f"Connection min_interval must be >= 7.5 ms, got {min_interval_ms!r} ms")
    if params.max_interval < CONN_INTERVAL_MIN_UNITS:
        raise ValueError(f"Connection max_interval must be >= 7.5 ms, got {max_interval_ms!r} ms")
    if params.min_interval > CONN_INTERVAL_MAX_UNITS or params.max_interval > CONN_INTERVAL_MAX_UNITS:
        raise ValueError("Connection interval exceeds BGAPI range")
    if params.max_interval < params.min_interval:
        raise ValueError(
            f"Connection max_interval must be >= min_interval, got {max_interval_ms!r} ms < {min_interval_ms!r} ms"
        )
    if params.timeout <= 0:
        log.warning("Connection supervision timeout %s is invalid. Using 100 (1.0 s).", params.timeout)
        params.timeout = 100
    if params.timeout < CONN_TIMEOUT_MIN_UNITS or params.timeout > CONN_TIMEOUT_MAX_UNITS:
        raise ValueError(
            "Connection supervision timeout must be between "
            f"{CONN_TIMEOUT_MIN_UNITS} and {CONN_TIMEOUT_MAX_UNITS} (10 ms units), got {params.timeout}"
        )
    # BLE stack constraint for supervision timeout:
    # timeout_ms must be > (1 + latency) * max_interval_ms * 2.
    max_interval_ms = connection_ms_from_units(params.max_interval)
    timeout_ms = Decimal(params.timeout) * CONN_SUPERVISION_TIMEOUT_UNIT_MS
    min_timeout_ms_exclusive = Decimal(1 + params.latency) * max_interval_ms * Decimal("2")
    if timeout_ms <= min_timeout_ms_exclusive:
        required_timeout = int(min_timeout_ms_exclusive / CONN_SUPERVISION_TIMEOUT_UNIT_MS) + 1
        raise ValueError(
            "Connection supervision timeout is too small: "
            f"timeout={params.timeout} ({timeout_ms} ms) must be > "
            f"{(1 + params.latency)} * {max_interval_ms} ms * 2 "
            f"(minimum valid value is {required_timeout} in 10 ms units). "
            "Regenerate the test configuration so connection.timeout is derived from connection.interval."
        )
    params.tx_power = connection_tx_power_from_dbm(params.tx_power)
    params.phy = advertising_phy_from_str(params.phy)
    return params


def sync_connection_config_actuals(config: dict, params: ConnectionParameters) -> None:
    connection = config.get("connection")
    if not isinstance(connection, dict):
        return

    actual_min_interval = _json_number_from_decimal(connection_ms_from_units(params.min_interval))
    actual_max_interval = _json_number_from_decimal(connection_ms_from_units(params.max_interval))

    if "interval" in connection:
        connection["interval"] = actual_max_interval
    if "min_interval" in connection:
        connection["min_interval"] = actual_min_interval
    if "max_interval" in connection:
        connection["max_interval"] = actual_max_interval


def read_dev_config(section, key=None, default=None, *, path="dev_config.json"):
    if path == "dev_config.json":
        data = load_effective_config(role="runtime")
    else:
        config_path = os.path.join(os.getcwd(), path)
        with open(config_path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)

    if key is None:
        return data.get(section, default)

    return data.get(section, {}).get(key, default)


def get_ble_dev(serialPort):
    try:
        xapi_path = os.getenv("BGAPI_XAPI") or read_dev_config("ble", "xapi")
        if not xapi_path:
            raise RuntimeError(
                "Missing BGAPI XAPI path. Set dev_config.json 'ble.xapi' or environment variable BGAPI_XAPI."
            )

        dev = BGLib(
            SerialConnector(serialPort),
            xapi_path)

        return dev
    except Exception as e:
        log.error(f"Cannot create the BGAPI interface with the device. Reason : {e}")
        raise


def open_dev(dev):
    try:
        dev.open()
        dev.bt.system.reboot()
        sleep(0.5)
    except Exception:
        log.exception("Failed to open/reset BGAPI device")
        raise

def bgapi_event_queue_flush(dev) -> int:
    """Discard BGAPI events already buffered by BGLib."""
    events = dev.get_events(timeout=0)
    if not events:
        return 0

    names = [f"{evt._class_name}.{evt._msg_name}" for evt in events]
    log.info("Discarded %d queued BGAPI event(s): %s", len(events), ", ".join(names))
    return len(events)

def bgapi_check_event(dev,
                      event_class,
                      event_name,
                      condition,
                      eventTimeout=0.2,
                      maxTime=5,
                      debug=False):
    """
    Check a BGAPI event and return the event itself if there is
    any processing required for it.

    :dev: BGAPI Dev
    :event_class: BGAPI Class ID as a string
    :event_name: BGAPI Event ID as a string
    :condition: Condition to find the event
    :eventTimeout: Maximum time to wait for one event from the dev queue
    :maxTime: Maximum total time to wait for the matching event
    """
    seen = []

    # Avoid Decimal type errors and use a monotonic deadline for the total wait.
    eventTimeout = float(eventTimeout)
    maxTime = float(maxTime)
    if eventTimeout <= 0:
        raise ValueError("eventTimeout must be greater than zero")
    deadline = monotonic() + maxTime

    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break

        # Read one event at a time. This keeps events after the match in the
        # device queue for the next wait instead of consuming a whole batch.
        evt = dev.get_event(timeout=min(eventTimeout, remaining))
        if evt is None:
            continue

        seen.append(evt)
        if debug:
            log.info(f"> DEBUG BGAPI Evt > {evt}\n")
        if evt._class_name == event_class and evt._msg_name == event_name:
            if condition(evt):
                log.info(f"{event_class}_{event_name} found")
                return evt

    raise BGAPIEventTimeoutError(
        event_class=event_class,
        event_name=event_name,
        max_time=maxTime,
        event_timeout=eventTimeout,
        seen_events=seen
    )


def get_device_addr(dev):
    rsp = dev.bt.system.get_identity_address()
    assert rsp.result == 0
    return rsp.address


def is_conn_handle_valid(handle):
    return handle is not None and handle != 255 and handle >= 0


def close_connection(dev, conn_handle):
    try:
        if is_conn_handle_valid(conn_handle):
            log.info("Closing partial central connection conn_handle %s", conn_handle)
            dev.bt.connection.close(conn_handle)

    except Exception as ex:
        log.debug("Error while closing central partial connection: %s", ex)


def connection_config_params(dev,
                             params: ConnectionParameters,
                             *,
                             default_preferred_phy=None,
                             default_accepted_phy=PHY_ANY):
    dev.bt.connection.set_default_parameters(
        params.min_interval,
        params.max_interval,
        params.latency,
        params.timeout,
        params.min_ce_lenght,
        params.max_ce_lenght)

    if default_preferred_phy is None:
        default_preferred_phy = params.phy
    dev.bt.connection.set_default_preferred_phy(
        default_preferred_phy,
        default_accepted_phy,
    )
    # ATT MTU must be at least 23. Treat rx_payload_length as payload sizing,
    # not a request to force an invalid MTU during default connection setup.
    if params.rx_payload_length >= 23:
        dev.bt.gatt.set_max_mtu(params.rx_payload_length)


def connection_set_live_params(dev,
                               conn_handle,
                               params: ConnectionParameters):
    """
        Set connection parameters that cannot be set as a default value:w
    """
    connection_set_preferred_phy(dev, conn_handle, params)

    dev.bt.connection.set_tx_power(
        conn_handle,
        params.tx_power
    )
    # TX payload length
    dev.bt.connection.set_data_length(
        conn_handle,
        params.tx_payload_length,
        328
    )
    bgapi_check_event(
                dev,
                "connection",
                "data_length",
                lambda evt: evt.connection == conn_handle,
                eventTimeout=1,
                maxTime=5,
    )


def connection_wait_for_phy_status(dev, conn_handle, phy, connTimeout=5.0):
    return bgapi_check_event(
        dev,
        "connection",
        "phy_status",
        lambda evt: evt.connection == conn_handle and evt.phy == phy,
        eventTimeout=1,
        maxTime=connTimeout,
    )


def connection_set_preferred_phy(dev,
                                 conn_handle,
                                 params: ConnectionParameters,
                                 connTimeout=5.0,
                                 accepted_phy=PHY_ANY,
                                 event_dev=None,
                                 event_conn_handle=None):
    rsp = dev.bt.connection.set_preferred_phy(
        conn_handle,
        params.phy,
        accepted_phy,
    )
    log.info(
        "PHY preference request: connection=%s preferred_phy=%s accepted_phy=%s result=%s",
        conn_handle,
        params.phy,
        accepted_phy,
        rsp.result,
    )
    if params.phy != connection_open_phy(params.phy):
        connection_wait_for_phy_status(
            event_dev if event_dev is not None else dev,
            event_conn_handle if event_conn_handle is not None else conn_handle,
            params.phy,
            connTimeout=connTimeout,
        )



def connect_devices(central,
                    peripheral,
                    parameters: ConnectionParameters,
                    retry_sleep=1.0,
                    max_retries=5,
                    connTimeout=10.0,
                    evtTimeout=5.0,
                    restart_advertising=None):
    """
    Connect two BLE devices where the peripheral has started Connectable Advertising,
    with a maximum number of retries
    """
    central_conn = -1
    peripheral_conn = -1

    rsp = peripheral.bt.system.get_identity_address()
    peripheral_addr = rsp.address
    peripheral_addr_type = rsp.type

    central_addr = central.bt.system.get_identity_address().address

    reference_2m_sequence = parameters.phy == PHY_2M
    connection_config_params(
        central,
        parameters,
        default_preferred_phy=PHY_1M if reference_2m_sequence else None,
        default_accepted_phy=PHY_ANY,
    )
    connection_config_params(
        peripheral,
        parameters,
        default_preferred_phy=PHY_1M if reference_2m_sequence else None,
        default_accepted_phy=(PHY_1M | PHY_2M) if reference_2m_sequence else PHY_ANY,
    )

    for attempt in range(max_retries):
        central_conn = -1
        peripheral_conn = -1

        log.info("Connection attempt %d/%d", attempt + 1, max_retries)
        log.info(
            "Connecting: interval=%s latency=%s timeout=%s phy=%s",
            parameters.min_interval,
            parameters.latency,
            connTimeout,
            parameters.phy,
        )

        rsp = central.bt.connection.open(
            peripheral_addr,
            peripheral_addr_type,
            connection_open_phy(parameters.phy),
        )
        assert rsp.result == 0

        try:
            central_event = bgapi_check_event(
                central,
                "connection",
                "opened",
                lambda evt: evt.address == peripheral_addr,
                eventTimeout=evtTimeout,
                maxTime=connTimeout,
            )
            central_conn = central_event.connection

            peripheral_event = bgapi_check_event(
                peripheral,
                "connection",
                "opened",
                lambda evt: evt.address == central_addr,
                eventTimeout=evtTimeout,
                maxTime=connTimeout,
            )
            peripheral_conn = peripheral_event.connection

            if is_conn_handle_valid(central_conn) and is_conn_handle_valid(peripheral_conn):
                log.info(
                    "Waiting up to %.3f s (7 connection intervals) for connection.parameters",
                    connTimeout,
                )
                connection_parameters_event = bgapi_check_event(
                    central,
                    "connection",
                    "parameters",
                    lambda evt: evt.connection == central_conn,
                    eventTimeout=evtTimeout,
                    maxTime=connTimeout,
                )
                log.info(
                    "Connection parameters established: interval=%s latency=%s timeout=%s",
                    connection_parameters_event.interval,
                    connection_parameters_event.latency,
                    connection_parameters_event.timeout,
                )

                if reference_2m_sequence:
                    log.info(
                        "Waiting for peripheral connection.phy_status at initial 1M PHY"
                    )
                    connection_wait_for_phy_status(
                        peripheral,
                        peripheral_conn,
                        PHY_1M,
                        connTimeout=connTimeout,
                    )

                log.info(
                    "Waiting up to %.3f s (7 connection intervals) for connection.phy_status on %s",
                    connTimeout,
                    "peripheral" if reference_2m_sequence else "central",
                )
                connection_set_preferred_phy(
                    central,
                    central_conn,
                    parameters,
                    connTimeout= 5.0 * connTimeout,
                    accepted_phy=PHY_2M if reference_2m_sequence else PHY_ANY,
                    event_dev=peripheral if reference_2m_sequence else None,
                    event_conn_handle=peripheral_conn if reference_2m_sequence else None,
                )
                log.info("Devices connected")
                return central_conn, peripheral_conn

        except BGAPIEventTimeoutError as e:
            log.warning("Connection attempt %d/%d failed. Err: %s",
                        attempt + 1,
                        max_retries,
                        e)

            close_connection(central, central_conn)
            close_connection(peripheral, peripheral_conn)

            if restart_advertising is not None and attempt < max_retries - 1:
                log.info("Restarting connectable advertising before next connection attempt")
                restart_advertising()

            sleep(retry_sleep)
            continue

    raise ConnectionError(
        f"Could not establish connection between central ({getattr(central, 'name', repr(central))}) "
        f"and peripheral ({getattr(peripheral, 'name', repr(peripheral))}) after {max_retries} attempts"
    )
