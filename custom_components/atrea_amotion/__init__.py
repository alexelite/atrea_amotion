"""Atrea aMotion integration for Home Assistant."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import timedelta
from time import monotonic
from typing import Any

import websocket
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import Throttle

from .const import API_TIMEOUT, CONF_DEBUG_LOGGING, DOMAIN, LOGGER
from .discovery import async_rediscover_config_entry
from .identity import device_identity, serial_number
from .registry_migration import async_migrate_registry
from .state_messages import hass_language, preload_state_messages, translate_state_message, translation_key_for

MIN_TIME_BETWEEN_UPDATES = timedelta(seconds=60)
PERIODIC_REFRESH_INTERVAL = 60
RECONNECT_MAX_INTERVAL = 300
REDISCOVERY_INTERVAL = 300
REDISCOVERY_FAILURE_THRESHOLD = 2
CONTROL_BURST_REFRESH_INTERVAL = 5
CONTROL_BURST_REFRESH_CYCLES = 2
STATE_DISPATCH_DEBOUNCE_SECONDS = 1.0
OPTIONAL_INITIAL_STATE_TIMEOUT = 5
# Values of user-configured inputs (humidity, CO2, ...) shown on the unit's Monitoring page.
TRIGGER_VALUES_ENDPOINT = "control_admin/config/get_triggered_variable_list"

SOCK_CONNECTED = "Open"
SOCK_DISCONNECTED = "Close"
SOCK_ERROR = "Error"
N_RETRY = 5
WS_RETRY = 10

PLATFORMS = [
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.FAN,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
]


@dataclass(slots=True)
class AtreaCapabilities:
    """Capabilities derived from the unit control scheme."""

    requests: set[str] = field(default_factory=set)
    config_fields: set[str] = field(default_factory=set)
    unit_fields: set[str] = field(default_factory=set)
    state_fields: set[str] = field(default_factory=set)
    enum_values: dict[str, list[str]] = field(default_factory=dict)
    range_types: dict[str, dict[str, Any]] = field(default_factory=dict)
    diagram_components: dict[str, Any] = field(default_factory=dict)
    diagram_fields: set[str] = field(default_factory=set)
    base_states: dict[int, dict[str, Any]] = field(default_factory=dict)

    @property
    def has_supply_fan_control(self) -> bool:
        return "fan_power_req_sup" in self.requests

    @property
    def has_extract_fan_control(self) -> bool:
        return "fan_power_req_eta" in self.requests

    @property
    def has_unified_fan_control(self) -> bool:
        return "fan_power_req" in self.requests

    @property
    def has_climate_control(self) -> bool:
        return {"work_regime", "temp_request"}.issubset(self.requests)

    @property
    def has_bypass_control(self) -> bool:
        return "bypass_control_req" in self.requests

    def range_for(self, variable: str) -> dict[str, Any]:
        """Return range metadata for a variable."""
        return self.range_types.get(variable, {})

    def enum_for(self, variable: str) -> list[str]:
        """Return enum values for a variable."""
        return self.enum_values.get(variable, [])


@dataclass(slots=True)
class AtreaState:
    """Current unit state."""

    discovery: dict[str, Any] = field(default_factory=dict)
    requests: dict[str, Any] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    unit: dict[str, Any] = field(default_factory=dict)
    active_states: dict[str, Any] = field(default_factory=dict)
    derived: dict[str, Any] = field(default_factory=dict)
    control_panel: dict[str, Any] = field(default_factory=dict)
    disposable_plan: dict[str, Any] = field(default_factory=dict)
    ui_diagram_data: dict[str, Any] = field(default_factory=dict)
    moments: dict[str, Any] = field(default_factory=dict)
    modbus: dict[str, Any] = field(default_factory=dict)
    update: dict[str, Any] = field(default_factory=dict)
    trigger_values: dict[str, dict[str, Any]] = field(default_factory=dict)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the integration from a config entry."""
    # Warm the state-message cache off the event loop; websocket handlers only hit the cache.
    await hass.async_add_executor_job(preload_state_messages, hass_language(hass))
    atrea = None
    try:
        _apply_logger_options(entry)
        atrea = await _async_build_coordinator(hass, entry.data)
        await atrea.async_initialize()
        _validate_unit_serial(entry.data, atrea)
    except Exception as err:
        if atrea is not None:
            await atrea.async_shutdown()
        rediscovered = await async_rediscover_config_entry(hass, entry.data)
        if rediscovered is None:
            raise ConfigEntryNotReady from err

        updated_data = dict(entry.data)
        updated_data[CONF_HOST] = rediscovered.get("ip") or rediscovered.get("source_ip")
        updated_data["network_mac"] = rediscovered.get("mac") or updated_data.get("network_mac")
        updated_data["unit_name"] = rediscovered.get("unit_name") or updated_data.get("unit_name")
        updated_data["model"] = rediscovered.get("model") or updated_data.get("model")
        updated_data["version"] = rediscovered.get("version") or updated_data.get("version")
        updated_data["production_number"] = (
            rediscovered.get("production_number") or updated_data.get("production_number")
        )
        updated_data["board_number"] = (
            rediscovered.get("board_number") or updated_data.get("board_number")
        )
        updated_data["mac"] = updated_data.get("board_number") or updated_data.get("mac")
        hass.config_entries.async_update_entry(
            entry,
            data=updated_data,
            title=updated_data.get("unit_name") or updated_data[CONF_HOST],
        )

        try:
            atrea = await _async_build_coordinator(hass, updated_data)
            await atrea.async_initialize()
            _validate_unit_serial(updated_data, atrea)
        except Exception as rediscovery_err:
            await atrea.async_shutdown()
            raise ConfigEntryNotReady from rediscovery_err

    updated_data = dict(entry.data)
    detected_serial = serial_number(atrea.state.discovery)
    if detected_serial and not serial_number(updated_data):
        updated_data["production_number"] = detected_serial
    if not updated_data.get("board_number") and atrea.state.discovery.get("board_number"):
        updated_data["board_number"] = atrea.state.discovery["board_number"]
    # Persist the chosen identity once; later metadata must never change it.
    if not updated_data.get("device_identity"):
        updated_data["device_identity"] = (
            f"production:{serial_number(updated_data)}"
            if serial_number(updated_data)
            else (
                f"board:{str(updated_data['board_number']).strip().lower()}"
                if updated_data.get("board_number")
                else device_identity(entry)
            )
        )
    if updated_data != entry.data:
        hass.config_entries.async_update_entry(entry, data=updated_data)
    atrea.expected_serial = serial_number(updated_data)
    atrea._serial_verified = (
        atrea.expected_serial is None
        or atrea.expected_serial == serial_number(atrea.state.discovery)
    )

    try:
        identity_aliases = async_migrate_registry(hass, entry)
    except Exception:
        await atrea.async_shutdown()
        raise

    atrea.config_entry = entry
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "atrea": atrea,
        "identity_aliases": identity_aliases,
        "options_unsub": entry.add_update_listener(_async_entry_updated),
        "stop_unsub": hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, atrea.async_shutdown
        ),
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    data = hass.data[DOMAIN].pop(entry.entry_id)
    options_unsub = data.get("options_unsub")
    if options_unsub is not None:
        options_unsub()
    if stop_unsub := data.get("stop_unsub"):
        stop_unsub()
    await data["atrea"].async_shutdown()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


def _validate_unit_serial(entry_data, coordinator) -> None:
    """Reject a different unit, even if it accepts the same credentials."""
    expected = serial_number(entry_data)
    if expected and expected != serial_number(coordinator.state.discovery):
        raise ConfigEntryNotReady("Unit serial does not match the configured unit")


async def _async_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry after configuration or options changes."""
    _apply_logger_options(entry)
    await hass.config_entries.async_reload(entry.entry_id)


def _apply_logger_options(entry: ConfigEntry) -> None:
    """Apply runtime logger settings from entry options."""
    debug_enabled = entry.options.get(
        CONF_DEBUG_LOGGING,
        entry.data.get(CONF_DEBUG_LOGGING, False),
    )
    LOGGER.setLevel(logging.DEBUG if debug_enabled else logging.NOTSET)


async def _async_build_coordinator(
    hass: HomeAssistant,
    entry_data: dict[str, Any],
) -> "AtreaAMotionCoordinator":
    """Create a coordinator from config entry data."""
    return AtreaAMotionCoordinator(
        hass=hass,
        name=entry_data[CONF_NAME],
        host=entry_data[CONF_HOST],
        username=entry_data[CONF_USERNAME],
        password=entry_data[CONF_PASSWORD],
        model=entry_data.get("model", "aMotion"),
        version=entry_data.get("version", "unknown"),
        expected_serial=serial_number(entry_data),
    )


class AtreaAMotionCoordinator:
    """Keep websocket transport, capabilities, and state in one place."""

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        host: str,
        username: str,
        password: str,
        model: str,
        version: str,
        expected_serial: str | None = None,
    ) -> None:
        self.hass = hass
        self.name = name
        self.host = host
        self.username = username
        self.password = password
        self.expected_serial = expected_serial
        self._serial_verified = expected_serial is None
        self.socket_state = SOCK_DISCONNECTED
        self.sent_counter = 0
        self._msg_id = 0
        self._token: str | None = None
        self._login_msg_id: int | None = None
        self._token_msg_id: int | None = None
        self._login_retry = 0
        self._authorized = False
        self._refresh_time = 60
        self._ready = asyncio.Event()
        self._discovery_ready = asyncio.Event()
        self._control_scheme_ready = asyncio.Event()
        self._ui_info_ready = asyncio.Event()
        self._user_config_ready = asyncio.Event()
        self._diagram_ready = asyncio.Event()
        self._moments_ready = asyncio.Event()
        self._modbus_ready = asyncio.Event()
        self._update_ready = asyncio.Event()
        self._trigger_values_ready = asyncio.Event()
        self._rejected_endpoints: set[str] = set()
        self._config_forbidden = False
        self._shutdown = False
        self._thread: threading.Thread | None = None
        self._refresh_task: asyncio.Task | None = None
        self._control_burst_task: asyncio.Task | None = None
        self._dispatch_pending = False
        self._dispatch_lock = threading.Lock()
        self._dispatch_handle: asyncio.TimerHandle | None = None
        self.ws: websocket.WebSocketApp | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self.config_entry: ConfigEntry | None = None
        self._connection_failures = 0
        self._next_connection_attempt_at = 0.0
        self._next_rediscovery_at = 0.0
        self._auth_pending = False
        self._auth_task: asyncio.Task | None = None
        self._pending_requests: dict[int, str] = {}
        self._response_waiters: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._last_message_at = monotonic()
        self._json_decoder = json.JSONDecoder()
        self._message_buffer = ""

        self.capabilities = AtreaCapabilities()
        self.state = AtreaState(discovery={"type": model, "version": version, "name": name})

    @property
    def model(self) -> str:
        return self.state.discovery.get("type") or self.state.discovery.get("name") or "aMotion"

    @property
    def version(self) -> str:
        return self.state.discovery.get("version", "unknown")

    @property
    def board_type(self) -> str | None:
        return self.state.discovery.get("board_type")

    @property
    def update_signal(self) -> str:
        return f"{DOMAIN}_{self.host}_update"

    @property
    def available(self) -> bool:
        """Require fresh live and maintenance data in the current connection."""
        return (
            not self._shutdown
            and self.socket_state == SOCK_CONNECTED
            and self._authorized
            and self._serial_verified
            and self._ui_info_ready.is_set()
            and self._diagram_ready.is_set()
            and self._moments_ready.is_set()
        )

    async def async_initialize(self) -> None:
        """Open websocket, authenticate, and load initial metadata."""
        self._loop = asyncio.get_running_loop()
        if not await self.connect_wss():
            raise ConfigEntryNotReady("Unable to connect to websocket")

        await self.async_request("discovery")
        await self.async_request("ui_control_scheme")
        await self.async_request("user_config_get")
        await self.async_request("ui_diagram_scheme")
        await self.async_request("ui_info")
        await self.async_request("ui_diagram_data")
        await self.async_request("control_admin/config/moments/get")
        await self.async_request("modbus")
        await self.async_request("update")
        await self.async_request("control_panel")
        await self.async_request(TRIGGER_VALUES_ENDPOINT)
        await asyncio.wait_for(self._discovery_ready.wait(), timeout=10)
        await asyncio.wait_for(self._control_scheme_ready.wait(), timeout=10)
        await asyncio.wait_for(self._ui_info_ready.wait(), timeout=10)
        await asyncio.wait_for(self._user_config_ready.wait(), timeout=10)
        if self._config_forbidden:
            # Do not create settings this account can neither read nor confirm.
            self.capabilities.config_fields = set()
        await asyncio.wait_for(self._diagram_ready.wait(), timeout=10)
        await asyncio.wait_for(self._moments_ready.wait(), timeout=10)
        await self._async_wait_for_optional_initial_state()
        self._ensure_refresh_task()

    async def _async_wait_for_optional_initial_state(self) -> None:
        """Wait briefly for optional values needed by the switch and sensor platforms."""
        try:
            await asyncio.wait_for(
                asyncio.gather(
                    self._modbus_ready.wait(),
                    self._update_ready.wait(),
                    self._trigger_values_ready.wait(),
                ),
                timeout=OPTIONAL_INITIAL_STATE_TIMEOUT,
            )
        except TimeoutError:
            pass

    async def async_shutdown(self, event=None) -> None:
        """Stop the websocket connection."""
        self._shutdown = True
        self.socket_state = SOCK_DISCONNECTED
        self._authorized = False
        if self._dispatch_handle is not None:
            self._dispatch_handle.cancel()
            self._dispatch_handle = None
        tasks = []
        if self._auth_task is not None:
            self._auth_task.cancel()
            tasks.append(self._auth_task)
            self._auth_task = None
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            tasks.append(self._refresh_task)
            self._refresh_task = None
        if self._control_burst_task is not None:
            self._control_burst_task.cancel()
            tasks.append(self._control_burst_task)
            self._control_burst_task = None
        if self.ws is not None:
            await self.hass.async_add_executor_job(self.ws.close)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._thread is not None and self._thread.is_alive():
            await self.hass.async_add_executor_job(self._thread.join, 5)
        for waiter in self._response_waiters.values():
            if not waiter.done():
                waiter.cancel()
        self._response_waiters.clear()

    def async_state(self) -> AtreaState:
        """Return the current state snapshot."""
        return self.state

    def async_capabilities(self) -> AtreaCapabilities:
        """Return the current capability snapshot."""
        return self.capabilities

    @property
    def trigger_values(self) -> dict[str, dict[str, Any]]:
        """Return the values of user-configured inputs by their stable key."""
        return self.state.trigger_values

    def requested_value(self, key: str) -> Any:
        """Return a requested value."""
        return self.state.requests.get(key)

    def config_value(self, key: str) -> Any:
        """Return a configuration value."""
        return self.state.config.get(key)

    def unit_value(self, key: str) -> Any:
        """Return a measured unit value."""
        return self.state.unit.get(key)

    def value(self, key: str) -> Any:
        """Return a flattened value from the known state buckets."""
        if key in self.state.derived:
            return self.state.derived.get(key)
        if key in self.state.unit:
            return self.state.unit.get(key)
        if key in self.state.config:
            return self.state.config.get(key)
        if key in self.state.requests:
            return self.state.requests.get(key)
        return self.state.control_panel.get(key)

    @Throttle(MIN_TIME_BETWEEN_UPDATES)
    async def async_update(self) -> None:
        """Refresh the current unit state."""
        await self.async_request("ui_info")
        await self.async_request("user_config_get")
        await self.async_request("ui_diagram_data")
        await self.async_request("control_admin/config/moments/get")
        if TRIGGER_VALUES_ENDPOINT not in self._rejected_endpoints:
            await self.async_request(TRIGGER_VALUES_ENDPOINT)

    async def async_request(self, endpoint: str, args: Any = None) -> bool:
        """Send a websocket request."""
        message_id, success = await self._async_send_request(endpoint, args)
        if not success:
            self._pending_requests.pop(message_id, None)
        return success

    async def _async_request_message(
        self, endpoint: str, args: Any = None, timeout: float = API_TIMEOUT
    ) -> dict[str, Any] | None:
        """Send a websocket request and await its direct response."""
        message_id, success = await self._async_send_request(endpoint, args, expect_response=True)
        if not success:
            self._pending_requests.pop(message_id, None)
            self._response_waiters.pop(message_id, None)
            return None

        waiter = self._response_waiters[message_id]
        try:
            return await asyncio.wait_for(waiter, timeout=timeout)
        except TimeoutError:
            LOGGER.warning("Timed out waiting for %s response", endpoint)
            self._pending_requests.pop(message_id, None)
            return None
        finally:
            self._response_waiters.pop(message_id, None)

    async def _async_send_request(
        self, endpoint: str, args: Any = None, expect_response: bool = False
    ) -> tuple[int, bool]:
        """Allocate an id, enqueue response tracking, and publish the request."""
        async with self._lock:
            self._msg_id += 1
            message_id = self._msg_id
            payload = {"endpoint": endpoint, "id": message_id, "args": args}
            self._pending_requests[message_id] = endpoint
            if expect_response:
                self._response_waiters[message_id] = asyncio.get_running_loop().create_future()
            success = await self.publish_wss(payload)
        return message_id, success

    async def _async_command(
        self, endpoint: str, args: Any = None, *, reply_required: bool = True
    ) -> bool:
        """Send a command and report a refusal to the user.

        Return whether the unit confirmed the command. A missing reply is an
        error only when reply_required is set.
        """
        response = await self._async_request_message(endpoint, args)
        if response is not None and response.get("code") == "UNAUTHORIZED":
            LOGGER.warning(
                "Command %s rejected as unauthorized, reauthorizing websocket session", endpoint
            )
            if await self._async_reauthorize_session():
                response = await self._async_request_message(endpoint, args)

        if response is None:
            if reply_required:
                raise HomeAssistantError(
                    f"The unit did not confirm the command {endpoint}",
                    translation_domain=DOMAIN,
                    translation_key="command_no_reply",
                )
            return False

        code = response.get("code")
        if code == "OK":
            return True
        # Example: Forbidden: Missing permission "admin" for user "x" on device unit
        missing = re.search(r'Missing permission "(\w+)"', str(response.get("error")))
        if code == "FORBIDDEN" and missing:
            permission = {"admin": "Administrator", "control": "Control"}.get(
                missing[1], missing[1]
            )
            raise HomeAssistantError(
                f"The unit refused the command {endpoint}: "
                f"its account needs the {permission} permission",
                translation_domain=DOMAIN,
                translation_key="command_forbidden",
                translation_placeholders={"permission": permission},
            )
        raise HomeAssistantError(
            f"The unit refused the command {endpoint} (code {code})",
            translation_domain=DOMAIN,
            translation_key="command_refused",
            translation_placeholders={"code": str(code)},
        )

    async def async_control(self, variables: dict[str, Any]) -> bool:
        """Send control variables to the unit."""
        if not await self._async_command(
            "control", {"variables": variables}, reply_required=False
        ):
            return False

        self._apply_optimistic_control(variables)
        await self.async_request("control_panel")
        await self.async_request("ui_info")
        self._schedule_control_burst_refresh()
        return True

    async def async_reset_filter_interval(self) -> bool:
        """Confirm filter replacement on the unit."""
        await self._async_command("control_admin/config/moments/reset/filter")
        await self.async_request("control_admin/config/moments/get")
        await self.async_request("ui_info")
        return True

    async def async_set_unit_name(self, name: str) -> bool:
        """Set the unit name."""
        cleaned_name = name.strip()
        if not cleaned_name:
            return False

        await self._async_command("unit/set", {"name": cleaned_name})
        await self.async_request("discovery")
        return True

    async def async_set_modbus_enabled(self, enabled: bool) -> bool:
        """Enable or disable Modbus TCP."""
        await self._async_command("modbus/set", {"enable": enabled})
        await self.async_request("modbus")
        return True

    async def async_set_autoupdate_enabled(self, enabled: bool) -> bool:
        """Enable or disable firmware auto update."""
        await self._async_command("update/set", {"autoupdate": enabled})
        await self.async_request("update")
        return True

    async def async_set_config(self, key: str, value: Any) -> bool:
        """Set a persistent unit configuration value and confirm via readback."""
        variables = self._config_variables_for_write(key, value)
        # A lost reply is not final: the readback below shows the actual value.
        await self._async_command("config", {"variables": variables}, reply_required=False)

        await self.async_request("user_config_get")
        return self.state.config.get(key) == value

    async def async_reboot(self) -> bool:
        """Request a unit reboot."""
        # The unit may restart before it can reply.
        await self._async_command("reboot", reply_required=False)
        return True

    def _ensure_refresh_task(self) -> None:
        """Start the periodic refresh task if needed."""
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._periodic_refresh_loop())

    async def _periodic_refresh_loop(self) -> None:
        """Poll once a minute and back off while the unit is offline."""
        try:
            while not self._shutdown:
                delay = max(
                    PERIODIC_REFRESH_INTERVAL,
                    self._next_connection_attempt_at - monotonic(),
                )
                await asyncio.sleep(delay)
                if self._shutdown:
                    break
                try:
                    if not await self.connect_wss():
                        if await self._async_rediscover_host():
                            # Updating entry.data schedules the existing update
                            # listener, which reloads on the new host safely.
                            break
                        continue
                    await self.async_update()
                    await self.async_request("control_panel")
                except Exception:
                    LOGGER.exception("Periodic websocket refresh failed; retrying next cycle")
        except asyncio.CancelledError:
            return

    async def _async_rediscover_host(self) -> bool:
        """Find a new address for the same serial, at most every five minutes."""
        entry = self.config_entry
        if (
            self._shutdown
            or entry is None
            or not serial_number(entry.data)
            or self._connection_failures < REDISCOVERY_FAILURE_THRESHOLD
            or monotonic() < self._next_rediscovery_at
        ):
            return False
        self._next_rediscovery_at = monotonic() + REDISCOVERY_INTERVAL
        rediscovered = await async_rediscover_config_entry(self.hass, entry.data)
        if self._shutdown or rediscovered is None:
            return False
        # Validate again before persisting anything. Credentials and unit names
        # must never authorize changing to a different physical unit.
        if serial_number(rediscovered) != serial_number(entry.data):
            return False
        host = rediscovered.get("ip") or rediscovered.get("source_ip")
        if not host or host == self.host:
            return False
        LOGGER.info("Rediscovered a new address for config entry %s; reloading", entry.entry_id)
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_HOST: host}
        )
        return True

    def _schedule_control_burst_refresh(self) -> None:
        """Refresh rapidly for a short period after a control change."""
        if self._control_burst_task is not None and not self._control_burst_task.done():
            self._control_burst_task.cancel()
        self._control_burst_task = asyncio.create_task(self._control_burst_refresh_loop())

    async def _control_burst_refresh_loop(self) -> None:
        """Poll frequently after control changes to capture delayed transitions."""
        try:
            for _ in range(CONTROL_BURST_REFRESH_CYCLES):
                if self._shutdown:
                    break
                await asyncio.sleep(CONTROL_BURST_REFRESH_INTERVAL)
                await self.async_request("ui_diagram_data")
                await self.async_request("ui_info")
                await self.async_request("control_panel")
        except asyncio.CancelledError:
            return

    async def connect_wss(self) -> bool:
        """Serialize recovery and throttle all callers while the unit is offline."""
        async with self._connect_lock:
            if self._shutdown:
                return False
            if self.socket_state == SOCK_CONNECTED and self._authorized and self._serial_verified:
                return True
            if monotonic() < self._next_connection_attempt_at:
                return False
            connected = False
            try:
                connected = await self._async_connect_once()
                return connected
            finally:
                if connected:
                    self._connection_failures = 0
                    self._next_connection_attempt_at = 0.0
                    self._next_rediscovery_at = 0.0
                elif not self._shutdown:
                    self._connection_failures += 1
                    interval = min(
                        PERIODIC_REFRESH_INTERVAL * 2 ** min(self._connection_failures - 1, 3),
                        RECONNECT_MAX_INTERVAL,
                    )
                    self._next_connection_attempt_at = monotonic() + interval
                    LOGGER.debug("Connection recovery failed; next attempt in %s seconds", interval)

    async def _async_connect_once(self) -> bool:
        """Make one transport/authentication attempt, without immediate retries."""
        if not self._authorized and not self._auth_pending:
            self._login_retry = 0
        if self.socket_state != SOCK_CONNECTED:
            if not await self.open_wss_thread():
                return False
        try:
            async with asyncio.timeout(WS_RETRY):
                while self.socket_state != SOCK_CONNECTED:
                    if self._shutdown or self._thread is None or not self._thread.is_alive():
                        return False
                    await asyncio.sleep(1)
            if not self._authorized:
                await self.authenticate_with_server()
            await asyncio.wait_for(self._ready.wait(), timeout=10)
            if not self._authorized:
                return False
            if self.expected_serial and not self._serial_verified:
                # Requests can hold _lock while connecting. Serial verification
                # must not reacquire the request lock.
                self._msg_id += 1
                message_id = self._msg_id
                self._pending_requests[message_id] = "discovery"
                try:
                    if not await self.publish_wss({
                        "endpoint": "discovery", "id": message_id, "args": None
                    }):
                        return False
                    await asyncio.wait_for(self._discovery_ready.wait(), timeout=5)
                finally:
                    self._pending_requests.pop(message_id, None)
            return self._authorized and self._serial_verified
        except TimeoutError:
            if not self._authorized:
                self._auth_pending = False
                self._token = None
            LOGGER.debug("Timed out waiting for websocket authorization or identity")
            return False

    async def open_wss_thread(self) -> bool:
        """Open the websocket and run it in a background thread."""
        if self._shutdown:
            return False
        if self.socket_state == SOCK_CONNECTED:
            return True
        # Never replace an app while its receive thread is still running.
        if self.ws is not None:
            await self.hass.async_add_executor_job(self.ws.close)
        if self._thread is not None and self._thread.is_alive():
            await self.hass.async_add_executor_job(self._thread.join, 5)
            if self._thread.is_alive():
                LOGGER.warning("Previous websocket thread has not stopped; postponing reconnect")
                return False
        self._authorized = False
        self._auth_pending = False
        self._login_retry = 0
        self._reset_connection_state_on_loop()
        LOGGER.debug("Opening websocket to %s", self.host)
        try:
            self.ws = websocket.WebSocketApp(
                f"ws://{self.host}/api/ws",
                header={
                    "Connection": "keep-alive, Upgrade",
                    "handshakeTimeout": "10000",
                },
                on_message=self.on_message,
                on_close=self.on_close,
                on_open=self.on_open,
                on_error=self.on_error,
                on_pong=self.on_pong,
            )
            self._thread = threading.Thread(
                target=self.ws.run_forever,
                kwargs={"skip_utf8_validation": True},
                daemon=True,
            )
            self._thread.start()
            return True
        except websocket.WebSocketException as err:
            self.socket_state = SOCK_ERROR
            LOGGER.debug("Error while opening websocket: %s", err)
            return False

    async def authenticate_with_server(self) -> None:
        """Authenticate the websocket session."""
        if self._shutdown or self.socket_state != SOCK_CONNECTED or self._auth_pending:
            return
        if self._login_retry > 5:
            LOGGER.error("Too many login attempts")
            return

        self._ready.clear()
        self._authorized = False
        self._auth_pending = True
        self._msg_id += 1
        if self._token is None:
            self._login_retry += 1
            self._token_msg_id = None
            self._login_msg_id = self._msg_id
            sent = await self.publish_wss(
                {
                    "endpoint": "login",
                    "id": self._login_msg_id,
                    "args": {"username": self.username, "password": self.password},
                }
            )
            if not sent:
                self._auth_pending = False
            return

        self._login_msg_id = None
        self._token_msg_id = self._msg_id
        sent = await self.publish_wss(
            {
                "endpoint": "login",
                "id": self._token_msg_id,
                "args": {"token": self._token},
            }
        )
        if not sent:
            self._auth_pending = False

    def _schedule_authentication(self) -> None:
        """Track follow-up login work so unload can cancel it."""
        if not self._shutdown:
            self._auth_task = asyncio.create_task(self.authenticate_with_server())

    async def _async_reauthorize_session(self) -> bool:
        """Reuse the normal connection path after authorization expires."""
        self._authorized = False
        self._auth_pending = False
        self._ready.clear()
        return await self.connect_wss()

    def on_error(self, ws, error) -> None:
        """Socket error event."""
        if ws is not None and ws is not self.ws:
            return
        details = f"(details: {error})" if error else ""
        LOGGER.debug("Websocket error %s", details)
        self.socket_state = SOCK_ERROR
        self._authorized = False
        self._call_on_loop(self._reset_socket_state_on_loop, ws)

    def on_close(self, ws, close_status_code, close_msg) -> None:
        """Socket close event."""
        if ws is not None and ws is not self.ws:
            return
        LOGGER.debug("Websocket closed: %s %s", close_status_code, close_msg)
        self.socket_state = SOCK_DISCONNECTED
        self._authorized = False
        if not self._call_on_loop(self._reset_socket_state_on_loop, ws):
            self._message_buffer = ""

    def _call_on_loop(self, callback, *args) -> bool:
        """Ignore late transport callbacks during and after HA shutdown."""
        if self._shutdown or self._loop is None or self._loop.is_closed():
            return False
        try:
            self._loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:
            return False
        return True

    def _reset_socket_state_on_loop(self, ws) -> None:
        """Ignore a queued reset from an already replaced transport."""
        if ws is None or ws is self.ws:
            self._reset_connection_state_on_loop()

    def _reset_connection_state_on_loop(self) -> None:
        """Clear state that must not leak into another websocket session."""
        self._ready.clear()
        self._auth_pending = False
        self._login_msg_id = None
        self._token_msg_id = None
        self._serial_verified = self.expected_serial is None
        self._discovery_ready.clear()
        self._ui_info_ready.clear()
        self._diagram_ready.clear()
        self._moments_ready.clear()
        self._message_buffer = ""
        self._notify_state_changed()

    def on_pong(self, ws, message) -> None:
        """Socket pong event."""
        LOGGER.debug("Websocket pong received")

    def on_open(self, ws) -> None:
        """Prepare the current transport on the owning event loop."""
        if self._shutdown or (ws is not None and ws is not self.ws):
            ws.close()
            return
        self._call_on_loop(self._prepare_new_connection_on_loop, ws)

    @callback
    def _prepare_new_connection_on_loop(self, ws=None) -> None:
        """Let connect_wss own authentication; do not start a second login."""
        if self._shutdown or (ws is not None and ws is not self.ws):
            return
        LOGGER.debug("Websocket connected")
        self._reset_connection_state_on_loop()
        self._authorized = False
        self.socket_state = SOCK_CONNECTED
        self.sent_counter = 0
        self._last_message_at = monotonic()

    def on_message(self, ws, msg: str | bytes) -> None:
        """Socket message event."""
        if self._shutdown or (ws is not None and ws is not self.ws):
            return
        self.sent_counter = 0
        self._last_message_at = monotonic()

        if isinstance(msg, bytes):
            text = msg.decode("utf-8", errors="ignore")
        else:
            text = msg

        self._call_on_loop(self._handle_message_text_on_loop, text, ws)

    def _handle_message_text_on_loop(self, payload: str, ws=None) -> None:
        """Parse one or more JSON objects from a websocket text payload."""
        if self._shutdown or (ws is not None and ws is not self.ws):
            return
        self._message_buffer += payload

        while True:
            self._message_buffer = self._message_buffer.lstrip()
            if not self._message_buffer:
                return

            try:
                message, index = self._json_decoder.raw_decode(self._message_buffer)
            except json.JSONDecodeError as err:
                # Atrea occasionally concatenates or splits JSON texts across callbacks.
                # Keep partial payloads buffered and recover from obvious garbage prefixes.
                next_object = self._message_buffer.find("{", 1)
                if next_object > 0 and err.pos == 0:
                    LOGGER.debug("Dropping undecodable websocket prefix")
                    self._message_buffer = self._message_buffer[next_object:]
                    continue
                if len(self._message_buffer) > 65536:
                    LOGGER.warning("Discarding oversized undecodable websocket buffer")
                    self._message_buffer = ""
                return

            self._message_buffer = self._message_buffer[index:]
            if isinstance(message, dict):
                self._handle_message_on_loop(message)
            else:
                LOGGER.debug("Ignoring non-object websocket payload")

    def _handle_message_on_loop(self, message: dict[str, Any]) -> None:
        """Handle websocket messages on the HA event loop."""
        if self._shutdown:
            return
        # Login replies can carry a bare session token in response. Log only
        # metadata, after decoding complete messages, never raw frames or payloads.
        LOGGER.debug(
            "Received websocket message: endpoint=%s id=%s",
            message.get("endpoint"),
            message.get("id"),
        )
        message_id = message.get("id")
        if self._login_msg_id is not None and message_id == self._login_msg_id:
            self._auth_pending = False
            self._login_msg_id = None
            if message.get("code") == "OK":
                self._token = message.get("response")
                self._schedule_authentication()
            else:
                self._authorized = False
                self._ready.clear()
                LOGGER.warning("Websocket credential login failed with code %s", message.get("code"))
            self._resolve_response_waiter(message)
            return

        if self._token_msg_id is not None and message_id == self._token_msg_id:
            self._auth_pending = False
            self._token_msg_id = None
            self._authorized = message.get("code") == "OK"
            if self._authorized:
                self._login_retry = 0
                self._ready.set()
                self._notify_state_changed()
            else:
                self._ready.clear()
                self._token = None
                LOGGER.debug("Websocket token rejected; requesting a fresh token")
                self._schedule_authentication()
                self._notify_state_changed()
            self._resolve_response_waiter(message)
            return

        self._resolve_response_waiter(message)
        if message.get("code") == "UNAUTHORIZED":
            self._authorized = False
            self._ready.clear()
            self._pending_requests.pop(message_id, None)
            self._notify_state_changed()
            return
        if self._handle_rejected_initial_data(message):
            return
        self._process_message(message)

    def _handle_rejected_initial_data(self, message: dict[str, Any]) -> bool:
        """Treat an answered but unavailable optional endpoint as loaded.

        For example, user_config_get is FORBIDDEN for accounts without the unit's
        Administrator permission. Waiting for data the unit has already declined
        to send would block setup, or availability, forever.
        """
        message_id = message.get("id")
        endpoint = (
            self._pending_requests.get(message_id) if isinstance(message_id, int) else None
        )
        ready = {
            "user_config_get": self._user_config_ready,
            "ui_diagram_data": self._diagram_ready,
            "control_admin/config/moments/get": self._moments_ready,
            TRIGGER_VALUES_ENDPOINT: self._trigger_values_ready,
        }.get(endpoint)
        code = message.get("code")
        if ready is None or (
            code in (None, "OK") and isinstance(message.get("response"), dict)
        ):
            return False

        self._pending_requests.pop(message_id, None)
        if endpoint not in self._rejected_endpoints:
            self._rejected_endpoints.add(endpoint)
            if code == "FORBIDDEN":
                LOGGER.warning(
                    "Unit did not provide %s (code %s); enable the Administrator permission "
                    "for the unit account and reload the integration to use these values",
                    endpoint,
                    code,
                )
            else:
                LOGGER.warning(
                    "Unit did not provide %s (code %s); related values may be unavailable",
                    endpoint,
                    code,
                )
        if endpoint == "user_config_get" and code == "FORBIDDEN":
            self._config_forbidden = True
        if not ready.is_set():
            # Do not present values cached from an earlier connection as fresh.
            if endpoint == "user_config_get":
                self.state.config = {}
            elif endpoint == "ui_diagram_data":
                self.state.ui_diagram_data = {}
            elif endpoint == TRIGGER_VALUES_ENDPOINT:
                self.state.trigger_values = {}
            else:
                self.state.moments = {}
            self._refresh_derived_state()
            ready.set()
            self._notify_state_changed()
        return True

    def _resolve_response_waiter(self, message: dict[str, Any]) -> None:
        """Resolve any waiter blocked on a direct websocket response."""
        message_id = message.get("id")
        if not isinstance(message_id, int):
            return

        waiter = self._response_waiters.get(message_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(message)

    def _process_message(self, message: dict[str, Any]) -> None:
        """Parse websocket responses and events."""
        event = message.get("event")
        response = message.get("response")
        payload = message.get("args")

        if event == "ui_info":
            self._apply_ui_info(payload or {})
        elif event == "control_panel":
            self._apply_control_panel(payload or {})
            self._notify_state_changed()
        elif event == "unit_config":
            self._notify_state_changed()
            asyncio.create_task(self.async_request("discovery"))
        elif event == "control_invoked":
            self.state.control_panel.setdefault("invoked", payload or {})
            self._notify_state_changed()
        elif event == "disposable_plan":
            self.state.disposable_plan = payload or {}
            self._notify_state_changed()
        elif event == "triggered_variable_change":
            self._apply_trigger_value_changes(payload)
        elif event == "configuration_changed":
            # An input may have been added, renamed or removed.
            asyncio.create_task(self.async_request(TRIGGER_VALUES_ENDPOINT))
        elif response is not None:
            endpoint = self._endpoint_from_response(message)
            if endpoint == "discovery":
                self._apply_discovery(response)
            elif endpoint == "ui_control_scheme":
                self._apply_control_scheme(response)
            elif endpoint == "user_config_get":
                self._apply_user_config(response)
            elif endpoint == "ui_diagram_scheme":
                self._apply_diagram_scheme(response)
            elif endpoint == "ui_info":
                self._apply_ui_info(response)
            elif endpoint == "ui_diagram_data":
                self._apply_ui_diagram_data(response)
            elif endpoint == "control_admin/config/moments/get":
                self._apply_moments(response.get("get", response))
            elif endpoint == TRIGGER_VALUES_ENDPOINT:
                self._apply_trigger_values(response.get("get_triggered_variable_list"))
            elif endpoint == "modbus":
                self._apply_modbus(response)
            elif endpoint == "update":
                self._apply_update(response)
            elif endpoint == "control_panel":
                self._apply_control_panel(response.get("control_panel", response))
                self._notify_state_changed()

    def _endpoint_from_response(self, message: dict[str, Any]) -> str | None:
        """Best-effort endpoint detection for responses."""
        message_id = message.get("id")
        if isinstance(message_id, int):
            endpoint = self._pending_requests.pop(message_id, None)
            if endpoint is not None:
                return endpoint

        response = message.get("response")
        if not isinstance(response, dict):
            return None
        if "board_number" in response or "board_type" in response:
            return "discovery"
        if {"requests", "types", "unit"}.issubset(response):
            return "ui_control_scheme"
        if set(response) == {"variables"}:
            return "user_config_get"
        if "diagramType" in response or "components" in response:
            return "ui_diagram_scheme"
        if {"requests", "unit", "states"}.issubset(response):
            return "ui_info"
        if {
            "bypass_estim",
            "damper_io_state",
            "fan_eta_operating_time",
            "fan_sup_operating_time",
        }.intersection(response):
            return "ui_diagram_data"
        if {
            "filters",
            "lastFilterReset",
            "m1_register",
            "m2_register",
            "uv_lamp_register",
            "uv_lamp_service_life",
            "get",
        }.intersection(response):
            return "control_admin/config/moments/get"
        if {"active", "enable", "clients", "port"}.intersection(response):
            return "modbus"
        if {"autoupdate", "check", "status"}.intersection(response):
            return "update"
        if "control_panel" in response:
            return "control_panel"
        if "get_triggered_variable_list" in response:
            return TRIGGER_VALUES_ENDPOINT
        return None

    def _apply_discovery(self, response: dict[str, Any]) -> None:
        """Store discovery metadata."""
        self._serial_verified = (
            self.expected_serial is None
            or serial_number(response) == self.expected_serial
        )
        if not self._serial_verified:
            LOGGER.error("Connected unit serial does not match the configured unit")
            self._notify_state_changed()
            return
        self.state.discovery.update(response)
        self._discovery_ready.set()
        self._notify_state_changed()

    def _apply_control_scheme(self, response: dict[str, Any]) -> None:
        """Store capabilities from ui_control_scheme."""
        self.capabilities.requests = set(response.get("requests", []))
        self.capabilities.config_fields = set(response.get("config", []))
        self.capabilities.unit_fields = set(response.get("unit", []))
        self.capabilities.state_fields = set(response.get("states", []))
        self.capabilities.enum_values = {
            key: value.get("values", [])
            for key, value in response.get("types", {}).items()
            if value.get("type") == "enum"
        }
        self.capabilities.range_types = {
            key: value
            for key, value in response.get("types", {}).items()
            if value.get("type") == "range"
        }
        self._control_scheme_ready.set()
        self._notify_state_changed()

    def _apply_diagram_scheme(self, response: dict[str, Any]) -> None:
        """Store supplemental diagram metadata."""
        self.capabilities.diagram_components = response.get("components", {})
        # components: {group: {component: {"tooltips": [variable, ...]}}}
        self.capabilities.diagram_fields = {
            tooltip
            for group in self._as_dict(self.capabilities.diagram_components).values()
            if isinstance(group, dict)
            for component in group.values()
            if isinstance(component, dict)
            for tooltip in component.get("tooltips") or []
            if isinstance(tooltip, str)
        }
        self.capabilities.base_states = {
            item["id"]: item
            for item in response.get("baseStates", [])
            if isinstance(item, dict) and isinstance(item.get("id"), int)
        }
        self._notify_state_changed()

    def _apply_user_config(self, response: dict[str, Any]) -> None:
        """Store persistent user configuration values."""
        variables = response.get("variables", response)
        self.state.config = variables if isinstance(variables, dict) else {}
        self._refresh_derived_state()
        self._user_config_ready.set()
        self._notify_state_changed()

    def _apply_ui_info(self, response: dict[str, Any]) -> None:
        """Store current unit data."""
        self.state.requests = self._as_dict(response.get("requests"))
        self.state.unit = self._as_dict(response.get("unit"))
        states = self._as_dict(response.get("states"))
        self.state.active_states = self._as_dict(states.get("active"))
        self._refresh_derived_state()
        self._ui_info_ready.set()
        self._notify_state_changed()

    def _apply_ui_diagram_data(self, response: dict[str, Any]) -> None:
        """Store live diagram values."""
        diagram_data = response.get("ui_diagram_data", response)
        self.state.ui_diagram_data = (
            diagram_data if isinstance(diagram_data, dict) else {}
        )
        self._refresh_derived_state()
        self._diagram_ready.set()
        self._notify_state_changed()

    def _apply_moments(self, response: dict[str, Any]) -> None:
        """Store maintenance and filter counters."""
        self.state.moments = self._as_dict(response)
        self._refresh_derived_state()
        self._moments_ready.set()
        self._notify_state_changed()

    def _apply_control_panel(self, response: dict[str, Any]) -> None:
        """Store transient control panel values."""
        self.state.control_panel = self._as_dict(response)
        self._refresh_derived_state()

    def _apply_optimistic_control(self, variables: dict[str, Any]) -> None:
        """Apply a local optimistic update until the unit echoes fresh state."""
        self.state.requests.update(variables)
        stored = self.state.control_panel.setdefault("stored", {})
        current = self.state.control_panel.setdefault("current", {})
        stored.update(variables)
        current.update(variables)
        self._refresh_derived_state()
        self._notify_state_changed()

    def _apply_modbus(self, response: dict[str, Any]) -> None:
        """Store Modbus TCP state."""
        self.state.modbus = self._as_dict(response)
        self._refresh_derived_state()
        self._modbus_ready.set()
        self._notify_state_changed()

    def _apply_update(self, response: dict[str, Any]) -> None:
        """Store firmware update settings."""
        self.state.update = self._as_dict(response)
        self._refresh_derived_state()
        self._update_ready.set()
        self._notify_state_changed()

    @staticmethod
    def _trigger_value_key(item: Any) -> str | None:
        """Identify an input the same way as the unit's own web page."""
        if not isinstance(item, dict) or item.get("triggerId") is None:
            return None
        key = str(item["triggerId"])
        return f"{key}_{item['internalId']}" if item.get("internalId") else key

    def _apply_trigger_values(self, items: Any) -> None:
        """Store the full list of user-configured inputs."""
        self.state.trigger_values = {
            key: item
            for item in (items if isinstance(items, list) else [])
            if (key := self._trigger_value_key(item)) is not None
        }
        self._trigger_values_ready.set()
        self._notify_state_changed()

    def _apply_trigger_value_changes(self, items: Any) -> None:
        """Merge pushed changes, which carry values but not names and units."""
        for item in items if isinstance(items, list) else []:
            known = self.state.trigger_values.get(self._trigger_value_key(item))
            if known is not None and "value" in item:
                known["value"] = item["value"]
        self._notify_state_changed()

    @staticmethod
    def _as_int(value: Any) -> int | None:
        """Convert numeric-like values to int."""
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, str):
            try:
                return int(float(value))
            except ValueError:
                return None
        return None

    @staticmethod
    def _as_dict(value: Any) -> dict[str, Any]:
        """Return dictionaries as-is and coerce null-like payloads to an empty mapping."""
        return value if isinstance(value, dict) else {}

    def _infer_motor_role_mapping(
        self,
        motor_1_seconds: Any,
        motor_2_seconds: Any,
        supply_hours: Any,
        extract_hours: Any,
    ) -> str:
        """Infer whether raw motors can be mapped to supply/extract fans."""
        motor_1_hours = (
            int(motor_1_seconds // 3600)
            if isinstance(motor_1_seconds, (int, float))
            else None
        )
        motor_2_hours = (
            int(motor_2_seconds // 3600)
            if isinstance(motor_2_seconds, (int, float))
            else None
        )
        supply_value = self._as_int(supply_hours)
        extract_value = self._as_int(extract_hours)

        if None in {motor_1_hours, motor_2_hours, supply_value, extract_value}:
            return "unknown"

        m1_is_supply = motor_1_hours == supply_value
        m1_is_extract = motor_1_hours == extract_value
        m2_is_supply = motor_2_hours == supply_value
        m2_is_extract = motor_2_hours == extract_value

        if m1_is_supply and m2_is_extract and not (m1_is_extract or m2_is_supply):
            return "M1=supply, M2=extract"
        if m1_is_extract and m2_is_supply and not (m1_is_supply or m2_is_extract):
            return "M1=extract, M2=supply"
        if (
            motor_1_hours == motor_2_hours
            and supply_value == extract_value
            and motor_1_hours == supply_value
        ):
            return "ambiguous"
        return "ambiguous"

    def _refresh_derived_state(self) -> None:
        """Flatten cross-endpoint values that entities can consume directly."""
        active_states = self.state.active_states
        diagram = self.state.ui_diagram_data
        moments = self.state.moments
        filters = moments.get("filters") if isinstance(moments, dict) else None
        last_filter_reset = moments.get("lastFilterReset") if isinstance(moments, dict) else None
        stored = self.state.control_panel.get("stored", {})
        config = self.state.config
        modbus = self.state.modbus
        update = self.state.update
        notifications = self._build_active_notifications(active_states)
        warning_notifications = [item for item in notifications if item["kind"] == "warning"]
        fault_notifications = [item for item in notifications if item["kind"] == "fault"]
        highest_severity = max(
            (item["severity"] for item in notifications if isinstance(item.get("severity"), int)),
            default=None,
        )

        self.state.derived = {
            "bypass_estim": diagram.get("bypass_estim"),
            "damper_io_state": diagram.get("damper_io_state"),
            "fan_eta_operating_time": diagram.get("fan_eta_operating_time"),
            "fan_sup_operating_time": diagram.get("fan_sup_operating_time"),
            "preheater_factor": diagram.get("preheater_factor"),
            "filters": filters,
            "filter_due_date": filters,
            "lastFilterReset": last_filter_reset,
            "last_filter_reset": last_filter_reset,
            "m1_register": moments.get("m1_register"),
            "m2_register": moments.get("m2_register"),
            "motor_role_mapping": self._infer_motor_role_mapping(
                moments.get("m1_register"),
                moments.get("m2_register"),
                diagram.get("fan_sup_operating_time"),
                diagram.get("fan_eta_operating_time"),
            ),
            "uv_lamp_register": moments.get("uv_lamp_register"),
            "uv_lamp_service_life": moments.get("uv_lamp_service_life"),
            "active_state_count": len(active_states),
            "active_states": active_states,
            "active_state_names": [
                state.get("name")
                for state in active_states.values()
                if isinstance(state, dict) and state.get("name")
            ],
            "notifications": notifications,
            "notification_count": len(notifications),
            "warning_count": len(warning_notifications),
            "fault_count": len(fault_notifications),
            "has_warning": bool(warning_notifications),
            "has_fault": bool(fault_notifications),
            "highest_severity": highest_severity,
            "primary_message": notifications[0]["full_message"] if notifications else None,
            "warning": bool(warning_notifications),
            "fault": bool(fault_notifications),
            "filter_interval_active": any(
                isinstance(state, dict) and state.get("name") == "FILTER_INTERVAL"
                for state in active_states.values()
            ),
            "stored_bypass_control_req": stored.get("bypass_control_req"),
            "stored_fan_power_req": stored.get("fan_power_req"),
            "stored_fan_power_req_eta": stored.get("fan_power_req_eta"),
            "stored_fan_power_req_sup": stored.get("fan_power_req_sup"),
            "stored_temp_request": stored.get("temp_request"),
            "stored_work_regime": stored.get("work_regime"),
            "season_request": config.get("season_request"),
            "season_switch_temp": config.get("season_switch_temp"),
            "temp_oda_mean_interval": config.get("temp_oda_mean_interval"),
            "temp_ida_heater_hyst": config.get("temp_ida_heater_hyst"),
            "temp_ida_cooler_hyst": config.get("temp_ida_cooler_hyst"),
            "temp_cool_active_offset": config.get("temp_cool_active_offset"),
            "control_panel_visible": self.state.control_panel.get("visible"),
            "control_panel_remaining": self.state.control_panel.get("remaining"),
            "modbus_active": modbus.get("active"),
            "modbus_enabled": modbus.get("enable"),
            "modbus_port": modbus.get("port"),
            "modbus_clients": modbus.get("clients"),
            "autoupdate_enabled": update.get("autoupdate"),
            "update_check_enabled": update.get("check"),
            "update_status": update.get("status"),
        }

    def _config_variables_for_write(self, key: str, value: Any) -> dict[str, Any]:
        """Build a config payload, grouping related season settings when needed."""
        if key not in {
            "season_request",
            "season_switch_temp",
            "temp_oda_mean_interval",
        }:
            return {key: value}

        current = dict(self.state.config)
        current[key] = value
        season_request = current.get("season_request")
        if key == "season_request" and value not in {"AUTO_TODA", "AUTO_TODA_RATIO"}:
            return {"season_request": value}
        if season_request not in {"AUTO_TODA", "AUTO_TODA_RATIO"}:
            return {key: value}

        variables: dict[str, Any] = {
            "season_request": season_request,
            "season_switch_temp": current.get("season_switch_temp"),
            "temp_oda_mean_interval": current.get("temp_oda_mean_interval"),
        }
        return {
            name: current_value
            for name, current_value in variables.items()
            if current_value is not None
        }

    def _build_active_notifications(self, active_states: dict[str, Any]) -> list[dict[str, Any]]:
        """Normalize raw active states into UI-ready notifications."""
        notifications: list[dict[str, Any]] = []
        language = hass_language(self.hass)

        for state_id, state in active_states.items():
            if not isinstance(state, dict) or not state.get("active"):
                continue

            base_state = self.capabilities.base_states.get(int(state_id), {}) if str(state_id).isdigit() else {}
            code = self._state_code_for(base_state, state)
            purpose = self._state_purpose_for(base_state)
            severity = self._state_severity_for(base_state)
            kind = self._state_kind(purpose, severity)
            prefix = "E" if kind == "fault" else "S"
            message = translate_state_message(language, code) or code or f"State {state_id}"
            message_code = f"{prefix} {state_id}" if str(state_id) else prefix

            notifications.append(
                {
                    "id": int(state_id) if str(state_id).isdigit() else state_id,
                    "code": code,
                    "purpose": purpose,
                    "severity": severity,
                    "kind": kind,
                    "prefix": prefix,
                    "translation_key": translation_key_for(code),
                    "message": message,
                    "message_code": message_code,
                    "full_message": f"{message_code} - {message}" if message else message_code,
                    "active": True,
                }
            )

        return sorted(
            notifications,
            key=lambda item: (
                0 if item["kind"] == "fault" else 1,
                -(item["severity"] or 0),
                int(item["id"]) if isinstance(item["id"], int) else 999999,
                item["code"] or "",
            ),
        )

    @staticmethod
    def _state_code_for(base_state: dict[str, Any], state: dict[str, Any]) -> str | None:
        """Resolve the semantic websocket state code."""
        for key in ("type", "name"):
            value = base_state.get(key)
            if isinstance(value, str) and value:
                return value
        value = state.get("name")
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _state_purpose_for(base_state: dict[str, Any]) -> str | None:
        """Resolve the UI purpose for a base state."""
        value = base_state.get("purpose")
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _state_severity_for(base_state: dict[str, Any]) -> int | None:
        """Resolve the numeric severity for a base state."""
        value = base_state.get("severity")
        return value if isinstance(value, int) else None

    @staticmethod
    def _state_kind(purpose: str | None, severity: int | None) -> str:
        """Collapse Atrea purposes into card-friendly kinds."""
        if isinstance(purpose, str) and purpose.startswith("alarm"):
            return "fault"
        if isinstance(severity, int) and severity >= 5:
            return "fault"
        return "warning"

    def _notify_state_changed(self) -> None:
        """Broadcast updated state, coalescing bursts into one dispatcher tick."""
        if self._shutdown or (self._loop is not None and self._loop.is_closed()):
            return
        with self._dispatch_lock:
            if self._dispatch_pending:
                return
            self._dispatch_pending = True

        if self._loop is not None:
            if not self._call_on_loop(self._schedule_dispatch_on_loop):
                self._dispatch_pending = False
            return
        self.hass.add_job(self._dispatch_state_changed)

    @callback
    def _schedule_dispatch_on_loop(self) -> None:
        """Debounce bursts of websocket updates before dispatching to entities."""
        if self._shutdown:
            return
        if self._loop is None:
            self.hass.add_job(self._dispatch_state_changed)
            return

        if self._dispatch_handle is not None and not self._dispatch_handle.cancelled():
            return

        self._dispatch_handle = self._loop.call_later(
            STATE_DISPATCH_DEBOUNCE_SECONDS,
            self._dispatch_state_changed,
        )

    @callback
    def _dispatch_state_changed(self) -> None:
        """Dispatch a single pending state-change notification."""
        self._dispatch_handle = None
        with self._dispatch_lock:
            self._dispatch_pending = False
        if self._shutdown:
            return
        async_dispatcher_send(self.hass, self.update_signal)

    async def publish_wss(self, payload: dict[str, Any]) -> bool:
        """Publish through one verified transport without recursive login."""
        if self._shutdown:
            return False
        endpoint = payload.get("endpoint")
        handshake = endpoint in {"login", "discovery"}
        json_message = json.dumps(payload)
        LOGGER.debug(
            "Publishing websocket message: endpoint=%s id=%s",
            endpoint,
            payload.get("id"),
        )

        if (
            not handshake
            and self.sent_counter >= 5
            and self.ws is not None
            and monotonic() - self._last_message_at > 30
        ):
            LOGGER.warning("Websocket stopped answering, reconnecting")
            self.sent_counter = 0
            self.socket_state = SOCK_DISCONNECTED
            self._authorized = False
            self._reset_connection_state_on_loop()
            await self.hass.async_add_executor_job(self.ws.close)

        for attempt in range(1 if handshake else N_RETRY):
            if self._shutdown:
                return False
            # Login and discovery are sent by connect_wss while its lock is
            # held. They must never recurse back into the connection path.
            if not handshake and not await self.connect_wss():
                return False
            if self.socket_state == SOCK_CONNECTED and self.ws is not None:
                try:
                    await self.hass.async_add_executor_job(self.ws.send, json_message)
                    self.sent_counter += 1
                    return True
                except (websocket.WebSocketException, OSError) as err:
                    self.socket_state = SOCK_DISCONNECTED
                    self._authorized = False
                    self._reset_connection_state_on_loop()
                    LOGGER.debug("Websocket send error: %s", err)
            LOGGER.debug("Retrying websocket publish, attempt %s", attempt)
        return False
