"""Yale Smart Alarm CE control panel platform."""
from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
    CodeFormat,
)
from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity

from .const import ARM_STATE_DISARM, ARM_STATE_FULL, ARM_STATE_PARTIAL
from .entity import YaleAlarmEntity, setup_dynamic_platform
from .error_handler import async_handle_errors
from .panel_code import CONF_CODE_ARM_REQUIRED, CONF_PIN_USERS, check_code

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import YaleConfigEntry, YaleDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

# How long to show a just-commanded state before Yale's cloud confirms it.
_OPTIMISTIC_HOLD = 90  # seconds
# Extra polls after a command, so Yale's real state lands within seconds.
_CONFIRM_POLLS = (5, 15, 45, 95)
# A state Yale reports within this long of Home Assistant commanding it is
# taken to be that command, not a change made in the Yale app or on the keypad.
_COMMAND_WINDOW = 180  # seconds
# "Changed by" and the logbook name for changes made outside Home Assistant.
_YALE = "Yale"
_ACTION_NAMES: dict[AlarmControlPanelState, str] = {
    AlarmControlPanelState.DISARMED: "disarmed",
    AlarmControlPanelState.ARMED_HOME: "armed home",
    AlarmControlPanelState.ARMED_AWAY: "armed away",
}

# Limit parallel action calls to the Yale cloud API.
PARALLEL_UPDATES = 1

_ARM_STATE_MAP: dict[str, AlarmControlPanelState] = {
    ARM_STATE_DISARM: AlarmControlPanelState.DISARMED,
    ARM_STATE_PARTIAL: AlarmControlPanelState.ARMED_HOME,
    ARM_STATE_FULL: AlarmControlPanelState.ARMED_AWAY,
}

# The fourth member of Yale's arm-state enum, which is not an arm state:
# it carries an empty display label and is what an area reports before it
# has one.  Maps to no panel state, but is expected rather than odd.
_ARM_STATE_UNINITIALISED = "UNINITIALISED"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: YaleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Yale alarm control panel entities."""

    def _create_entities(
        coordinator: YaleDataUpdateCoordinator, known_keys: set[str],
    ) -> list[YaleAlarmControlPanel]:
        """Create entities for all current alarm areas, skipping already-known ones."""
        entities: list[YaleAlarmControlPanel] = []
        for alarm_id, alarm_data in coordinator.data["alarms"].items():
            info = alarm_data.get("info") or {}
            status = info.get("status") or {}
            areas = status.get("areaArmState") or []
            for area in areas:
                area_id = area.get("areaID")
                if not area_id:
                    continue
                key = f"{alarm_id}_{area_id}"
                if key not in known_keys:
                    known_keys.add(key)
                    area_name = area.get("name") if len(areas) > 1 else None
                    entities.append(
                        YaleAlarmControlPanel(coordinator, alarm_id, area_id, area_name),
                    )
        return entities

    setup_dynamic_platform(entry, async_add_entities, _create_entities)


class YaleAlarmControlPanel(YaleAlarmEntity, AlarmControlPanelEntity, RestoreEntity):
    """Represent a Yale alarm control panel area."""

    _attr_supported_features = (
        AlarmControlPanelEntityFeature.ARM_HOME
        | AlarmControlPanelEntityFeature.ARM_AWAY
    )

    def __init__(
        self,
        coordinator: YaleDataUpdateCoordinator,
        alarm_id: str,
        area_id: str,
        area_name: str | None = None,
    ) -> None:
        """Initialize the YaleAlarmControlPanel."""
        super().__init__(coordinator, alarm_id)
        self._area_id = area_id
        # Arm states already reported as unrecognised.  ``alarm_state`` is a
        # property, so it runs on every state read and would otherwise log
        # the same value indefinitely.
        self._reported_unknown_states: set[str] = set()
        self._attr_unique_id = f"{alarm_id}_{area_id}"
        if area_name:
            # Multi-area: use area name directly so each zone is distinguishable
            self._attr_name = area_name
        else:
            self._attr_translation_key = "alarm"

    async def async_added_to_hass(self) -> None:
        """Restore an exit delay that was still running before a restart.

        Yale reports a countdown only in the arm command's response, so
        without this a restart or reload mid-countdown reports the alarm
        as disarmed while it is arming.
        """
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is None:
            return
        end_iso = last_state.attributes.get("exit_delay_end")
        if not end_iso:
            return
        try:
            end = datetime.fromisoformat(end_iso)
        except (TypeError, ValueError):
            _LOGGER.debug(
                "Ignoring unparseable restored exit delay for %s: %r",
                self.entity_id,
                end_iso,
            )
            return
        self.coordinator.restore_exit_delay(
            self._area_id, int(end.timestamp() * 1000),
        )

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        """Return the current arm state.

        Priority order:
        1. Triggered, which always takes priority.
        2. Exit delay active, showing ARMING while the countdown runs.
        3. Arm state from the API for the steady state.

        Returns None when the state cannot be determined (shows
        "unknown" in the UI).
        """
        # Triggered outranks every other state.
        for area in self.alarm_status.get("areaAlarmState") or []:
            if area.get("areaID") == self._area_id and area.get("inAlarm"):
                return AlarmControlPanelState.TRIGGERED

        # Check exit delay, arming in progress.
        # exitTime comes from the arm command response (not polling data),
        # tracked per area so multi-area systems don't cross-contaminate.
        exit_end_ms = self.coordinator.get_area_exit_delay_end_ms(self._area_id)
        if exit_end_ms > 0:
            now_ms = datetime.now(tz=UTC).timestamp() * 1000
            if exit_end_ms > now_ms:
                return AlarmControlPanelState.ARMING

        # Just changed from Home Assistant: show the new state straight away
        # rather than waiting for Yale's cloud to catch up (it can lag by a
        # poll or two). Only set after Yale accepted the command.
        if self._optimistic_state() is not None:
            return self._optimistic_state()

        return self._api_arm_state()

    def _optimistic_state(self) -> AlarmControlPanelState | None:
        expected = getattr(self, "_expected_state", None)
        if expected is None:
            return None
        if time.monotonic() - getattr(self, "_expected_since", 0) > _OPTIMISTIC_HOLD:
            return None
        return expected

    def _api_arm_state(self) -> AlarmControlPanelState | None:
        """Return the arm state as Yale's cloud last reported it."""
        for area in self.alarm_status.get("areaArmState") or []:
            if area.get("areaID") == self._area_id:
                state = area.get("state")
                mapped = _ARM_STATE_MAP.get(state)
                if mapped is not None:
                    return mapped
                if (
                    state != _ARM_STATE_UNINITIALISED
                    and state not in self._reported_unknown_states
                ):
                    self._reported_unknown_states.add(state)
                    _LOGGER.warning(
                        "Alarm reported unrecognised arm state: %s", state,
                    )
                return None

        # Area not found, so the state is unknown
        _LOGGER.debug(
            "Area %s not found in alarm %s status data",
            self._area_id,
            self._alarm_id,
        )
        return None

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        """Return extra state attributes including exit delay end time."""
        exit_end_ms = self.coordinator.get_area_exit_delay_end_ms(self._area_id)
        if exit_end_ms > 0:
            try:
                dt = datetime.fromtimestamp(exit_end_ms / 1000, tz=UTC)
                return {"exit_delay_end": dt.isoformat()}
            except (OSError, ValueError, OverflowError):
                pass
        return {"exit_delay_end": None}

    @property
    def _pin_users(self) -> list[dict]:
        return list(self.coordinator.config_entry.options.get(CONF_PIN_USERS) or [])

    @property
    def code_format(self) -> CodeFormat | None:
        """Ask for a numeric PIN when anyone has one set in the options."""
        return CodeFormat.NUMBER if self._pin_users else None

    @property
    def code_arm_required(self) -> bool:
        """Return if arming needs a PIN too (disarming always does)."""
        return bool(self._pin_users) and self.coordinator.config_entry.options.get(
            CONF_CODE_ARM_REQUIRED, True,
        )

    async def _async_check_code(self, code: str | None, *, arming: bool) -> str | None:
        """Check the PIN if this action needs one; return whose it is."""
        users = self._pin_users
        if not users:
            return None
        if arming and not self.code_arm_required:
            # Not required, but a PIN typed anyway still says who it was.
            if not code:
                return None
        return await self.hass.async_add_executor_job(
            check_code, self.coordinator.config_entry.entry_id, users, code,
        )

    def _record_changed_by(self, who: str | None, action: str) -> None:
        """Show who did it on the entity and in the logbook."""
        self._attr_changed_by = who
        self._expected_since = time.monotonic()
        self._expected_state = {
            "disarmed": AlarmControlPanelState.DISARMED,
            "armed home": AlarmControlPanelState.ARMED_HOME,
            "armed away": AlarmControlPanelState.ARMED_AWAY,
        }[action]
        self._commanded_state = self._expected_state
        self._recent_commands = [
            (t, st) for t, st in getattr(self, "_recent_commands", [])
            if time.monotonic() - t < _COMMAND_WINDOW
        ] + [(time.monotonic(), self._expected_state)]
        self.async_write_ha_state()
        # Re-check Yale sooner than the normal poll so the real state
        # confirms (or corrects) the optimistic one quickly.
        for delay in _CONFIRM_POLLS:
            self.async_on_remove(
                async_call_later(self.hass, delay, self._async_confirm_poll),
            )
        # When arming, flip from "Arming" to armed the moment the exit
        # delay ends rather than at the next status check.
        exit_end_ms = self.coordinator.get_area_exit_delay_end_ms(self._area_id)
        wait = exit_end_ms / 1000 - datetime.now(tz=UTC).timestamp()
        if 0 < wait < 600:
            self.async_on_remove(
                async_call_later(self.hass, wait + 0.5, self._async_exit_delay_over),
            )
        if who:
            self._log(f"{action} by {who}")

    def _log(self, message: str) -> None:
        """Write a line to the Home Assistant logbook for this area."""
        self.hass.async_create_task(
            self.hass.services.async_call(
                "logbook", "log",
                {"name": getattr(self.hass.states.get(self.entity_id), "name", None) or "Alarm",
                 "message": message,
                 "entity_id": self.entity_id},
            ),
        )

    def _is_recent_command(self, state: AlarmControlPanelState) -> bool:
        return any(
            st == state and time.monotonic() - t < _COMMAND_WINDOW
            for t, st in getattr(self, "_recent_commands", [])
        )

    @callback
    def _async_exit_delay_over(self, _now: datetime) -> None:
        self.async_write_ha_state()

    async def _async_confirm_poll(self, _now: datetime) -> None:
        if getattr(self, "_expected_state", None) is not None:
            await self.coordinator.async_request_refresh()
        else:
            self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Clear 'changed by' when the state changes outside Home Assistant.

        A keypad, fob or the Yale app changing the area would otherwise
        leave the last Home Assistant user's name on it.
        """
        state = self._api_arm_state()
        previous = getattr(self, "_last_api_state", None)
        if state is not None:
            self._last_api_state = state
        if (
            previous is not None
            and state is not None
            and state != previous
            and state in _ACTION_NAMES
            and not self._is_recent_command(state)
        ):
            # Yale reports a new state that Home Assistant did not ask for:
            # it was changed in the Yale app, on the keypad or with a fob.
            self._attr_changed_by = _YALE
            self._commanded_state = None
            self._expected_state = None
            self._log(f"{_ACTION_NAMES[state]} from {_YALE} (app or keypad)")
            super()._handle_coordinator_update()
            return
        if state == getattr(self, "_expected_state", None) or self._optimistic_state() is None:
            # Yale has caught up, or the hold ran out: trust Yale again.
            self._expected_state = None
        commanded = getattr(self, "_commanded_state", None)
        if (
            self._attr_changed_by
            and self._attr_changed_by != _YALE
            and self._optimistic_state() is None
            and state not in (None, AlarmControlPanelState.ARMING, commanded)
        ):
            # Changed since by the keypad, a fob or the Yale app.
            self._attr_changed_by = None
            self._commanded_state = None
        super()._handle_coordinator_update()

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        """Check the PIN, then send the disarm command."""
        who = await self._async_check_code(code, arming=False)
        await self._async_disarm()
        self._record_changed_by(who, "disarmed")

    async def async_alarm_arm_home(self, code: str | None = None) -> None:
        """Check the PIN, then send the arm-home command."""
        who = await self._async_check_code(code, arming=True)
        await self._async_arm_home()
        self._record_changed_by(who, "armed home")

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        """Check the PIN, then send the arm-away command."""
        who = await self._async_check_code(code, arming=True)
        await self._async_arm_away()
        self._record_changed_by(who, "armed away")

    @async_handle_errors("disarm alarm")
    async def _async_disarm(self) -> None:
        await self.coordinator.async_disarm(self._alarm_id, [self._area_id])

    @async_handle_errors("arm home")
    async def _async_arm_home(self) -> None:
        await self.coordinator.async_arm_home(self._alarm_id, [self._area_id])

    @async_handle_errors("arm away")
    async def _async_arm_away(self) -> None:
        await self.coordinator.async_arm_away(self._alarm_id, [self._area_id])
