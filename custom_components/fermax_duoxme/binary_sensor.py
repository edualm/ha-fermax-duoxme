"""Binary sensor platform for FERMAX DuoxMe."""
import asyncio
import logging

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_ENABLE_LIVE_SNAPSHOT,
    DEFAULT_ENABLE_LIVE_SNAPSHOT,
    DOMAIN,
    INTEGRATION_NAME,
    NOTIFICATION_TYPE_CALL,
    NOTIFICATION_TYPE_CALL_ATTENDED,
    NOTIFICATION_TYPE_CALL_ENDED,
    NOTIFICATION_TYPE_KEY,
    SIGNAL_CALL_IMAGE_DONE,
    SIGNAL_NOTIFICATION_RECEIVED,
    SIGNAL_PUSH_CONNECTION_CHANGED,
)
from .push import FermaxPushListener

_LOGGER = logging.getLogger(__name__)

PUSH_DISCONNECT_DELAY_SECS = 30
# Longest wait for the live image before the ring sensor turns on anyway.
RING_IMAGE_WAIT_SECS = 10
# The ring sensor turns off on its own if CallAttend/CallEnd is missed.
RING_TIMEOUT_SECS = 120

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the FERMAX DuoxMe binary sensor platform."""
    listener: FermaxPushListener = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [FermaxCallSensor(entry), FermaxPushConnectionSensor(listener, entry)]
    )


class FermaxCallSensor(BinarySensorEntity):
    """Turn on when the doorbell rings, once the visitor's image is ready.

    With live capture enabled the sensor waits for the camera to finish the
    capture (at most RING_IMAGE_WAIT_SECS), so notifications triggered by it
    can include the image. If the call is answered or ends before then, it
    does not turn on at all. The ``fermax_duoxme_call`` event is the instant
    trigger. The sensor turns itself off after RING_TIMEOUT_SECS in case the
    CallAttend/CallEnd notification is missed.
    """

    _attr_has_entity_name = True
    _attr_name = "Ring"
    _attr_device_class = BinarySensorDeviceClass.OCCUPANCY
    _attr_is_on = False

    def __init__(self, entry: ConfigEntry) -> None:
        """Initialize the binary sensor."""
        self._entry = entry
        self._image_wait: asyncio.TimerHandle | None = None
        self._ring_timeout: asyncio.TimerHandle | None = None
        self._attr_unique_id = f"{entry.entry_id}_ring_sensor"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": INTEGRATION_NAME,
            "manufacturer": "FERMAX",
        }

    async def async_added_to_hass(self) -> None:
        """Register for dispatcher calls."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_NOTIFICATION_RECEIVED, self._handle_notification
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_CALL_IMAGE_DONE.format(entry_id=self._entry.entry_id),
                self._handle_image_done,
            )
        )
        self.async_on_remove(self._cancel_timers)

    @callback
    def _handle_notification(self, notification: dict) -> None:
        """Track call start and end without reacting to unrelated messages."""
        notification_type = notification.get(NOTIFICATION_TYPE_KEY)
        if notification_type == NOTIFICATION_TYPE_CALL:
            if self._attr_is_on:
                # Rang again while already on: keep it on for longer.
                self._turn_on()
            elif self._image_wait is not None:
                return
            elif self._entry.options.get(
                CONF_ENABLE_LIVE_SNAPSHOT, DEFAULT_ENABLE_LIVE_SNAPSHOT
            ):
                _LOGGER.debug("Ring received; waiting for the live image.")
                self._image_wait = self.hass.loop.call_later(
                    RING_IMAGE_WAIT_SECS, self._handle_image_wait_expired
                )
            else:
                self._turn_on()
        elif notification_type in (
            NOTIFICATION_TYPE_CALL_ATTENDED,
            NOTIFICATION_TYPE_CALL_ENDED,
        ):
            self._turn_off()
        # FERMAX also sends informational and device notifications; they must
        # not clear an active ring.

    @callback
    def _handle_image_done(self) -> None:
        """The camera finished its capture for the ringing call."""
        if self._image_wait is not None:
            self._turn_on()

    @callback
    def _handle_image_wait_expired(self) -> None:
        """The capture is taking too long; ring without waiting for it."""
        self._image_wait = None
        _LOGGER.info(
            "No live image after %ss; turning the ring sensor on anyway.",
            RING_IMAGE_WAIT_SECS,
        )
        self._turn_on()

    @callback
    def _handle_ring_timeout(self) -> None:
        """No CallAttend/CallEnd was received; assume the call is over."""
        self._ring_timeout = None
        _LOGGER.info(
            "No end of call received after %ss; turning the ring sensor off.",
            RING_TIMEOUT_SECS,
        )
        self._turn_off()

    @callback
    def _turn_on(self) -> None:
        self._cancel_timers()
        self._ring_timeout = self.hass.loop.call_later(
            RING_TIMEOUT_SECS, self._handle_ring_timeout
        )
        if not self._attr_is_on:
            _LOGGER.info("Ring sensor turned ON.")
            self._attr_is_on = True
            self.async_write_ha_state()

    @callback
    def _turn_off(self) -> None:
        self._cancel_timers()
        if self._attr_is_on:
            _LOGGER.info("Ring sensor turned OFF.")
            self._attr_is_on = False
            self.async_write_ha_state()

    @callback
    def _cancel_timers(self) -> None:
        for timer in (self._image_wait, self._ring_timeout):
            if timer is not None:
                timer.cancel()
        self._image_wait = None
        self._ring_timeout = None


class FermaxPushConnectionSensor(BinarySensorEntity):
    """Report FCM connectivity without recording brief reconnections."""

    _attr_has_entity_name = True
    _attr_name = "Push connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, listener: FermaxPushListener, entry: ConfigEntry) -> None:
        """Initialize the connection sensor."""
        self._listener = listener
        self._disconnect_timer: asyncio.TimerHandle | None = None
        self._attr_is_on = listener.push_connected
        self._attr_unique_id = f"{entry.entry_id}_push_connection"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": INTEGRATION_NAME,
            "manufacturer": "FERMAX",
        }

    async def async_added_to_hass(self) -> None:
        """Subscribe to FCM socket state changes."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_PUSH_CONNECTION_CHANGED,
                self._handle_connection_changed,
            )
        )
        self.async_on_remove(self._cancel_pending_disconnect)
        self._handle_connection_changed(self._listener.push_connected)

    @callback
    def _handle_connection_changed(self, connected: bool) -> None:
        """Report connections immediately, but allow a grace period for outages."""
        if connected:
            self._cancel_pending_disconnect()
            if not self._attr_is_on:
                self._attr_is_on = True
                self.async_write_ha_state()
            return
        if self._attr_is_on and self._disconnect_timer is None:
            self._disconnect_timer = self.hass.loop.call_later(
                PUSH_DISCONNECT_DELAY_SECS, self._mark_disconnected
            )

    @callback
    def _mark_disconnected(self) -> None:
        """Report an outage only if the socket is still disconnected."""
        self._disconnect_timer = None
        if self._listener.push_connected or not self._attr_is_on:
            return
        self._attr_is_on = False
        self.async_write_ha_state()

    @callback
    def _cancel_pending_disconnect(self) -> None:
        """Cancel delayed state updates on reconnection or entity removal."""
        if self._disconnect_timer is not None:
            self._disconnect_timer.cancel()
            self._disconnect_timer = None
