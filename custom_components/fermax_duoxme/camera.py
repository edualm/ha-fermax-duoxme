"""Camera platform for FERMAX DuoxMe."""
import asyncio
import logging
from typing import Optional

from homeassistant.components.camera import Camera
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import FermaxApi
from .const import (
    CONF_ENABLE_LIVE_SNAPSHOT,
    DEFAULT_ENABLE_LIVE_SNAPSHOT,
    DOMAIN,
    INTEGRATION_NAME,
    NOTIFICATION_PHOTO_ID_KEY,
    NOTIFICATION_ROOM_ID_KEY,
    NOTIFICATION_SOCKET_URL_KEY,
    NOTIFICATION_TYPE_CALL,
    NOTIFICATION_TYPE_CALL_ENDED,
    NOTIFICATION_TYPE_KEY,
    SIGNAL_CALL_IMAGE_DONE,
    SIGNAL_LISTENER_READY,
    SIGNAL_NOTIFICATION_RECEIVED,
)
from .push import FermaxPushListener

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the FERMAX DuoxMe camera platform."""
    listener = hass.data[DOMAIN][entry.entry_id]
    # No custom HTTP view: Home Assistant's authenticated camera endpoints
    # (camera_proxy / camera_proxy_stream) serve the image.
    async_add_entities([FermaxDoorbellCamera(listener, entry)])

class FermaxDoorbellCamera(Camera):
    """Representation of the FERMAX Doorbell camera."""
    _attr_has_entity_name = True
    _attr_name = "Doorbell"
    # Still images only: CameraEntityFeature.STREAM is not set, because there
    # is no video stream to offer.
    _attr_icon = "mdi:doorbell-video"

    def __init__(self, listener: FermaxPushListener, entry: ConfigEntry):
        """Initialize the camera."""
        super().__init__()
        self._listener = listener
        self.entry = entry
        self._api: Optional[FermaxApi] = None
        self._image: Optional[bytes] = None
        self._attr_unique_id = f"{entry.entry_id}_camera"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": INTEGRATION_NAME,
            "manufacturer": "FERMAX",
        }

    async def async_added_to_hass(self) -> None:
        """Handle entity addition."""
        self._api = self._listener._api
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_NOTIFICATION_RECEIVED, self._handle_notification
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_LISTENER_READY, self._fetch_latest_image
            )
        )
        if self._listener.ready_event.is_set():
            await self._fetch_latest_image()

    @callback
    def _handle_notification(self, notification: dict) -> None:
        """Capture the visitor on a call and fetch FERMAX's photo after it ends.

        FERMAX only publishes a call's photo once the call has ended, so
        fetching it at any other time (e.g. on CallAttend) would replace the
        live image of the current visitor with the previous visitor's photo.
        """
        notification_type = notification.get(NOTIFICATION_TYPE_KEY)
        if notification_type == NOTIFICATION_TYPE_CALL:
            if self.entry.options.get(
                CONF_ENABLE_LIVE_SNAPSHOT, DEFAULT_ENABLE_LIVE_SNAPSHOT
            ):
                self.hass.async_create_task(self._handle_incoming_call(notification))
        elif notification_type == NOTIFICATION_TYPE_CALL_ENDED:
            self.hass.async_create_task(self._delayed_fetch_latest_image())

    async def _handle_incoming_call(self, notification: dict) -> None:
        """Capture a live image of the visitor, then release the ring sensor."""
        try:
            image_bytes = await self._capture_live_image(notification)
            if image_bytes:
                self._image = image_bytes
                self.async_write_ha_state()
                _LOGGER.info("Live image captured.")
            else:
                _LOGGER.warning(
                    "Failed to capture live image; keeping the previous image."
                )
        finally:
            # The ring sensor waits for this so that notifications triggered by
            # it can include the new image.
            async_dispatcher_send(
                self.hass, SIGNAL_CALL_IMAGE_DONE.format(entry_id=self.entry.entry_id)
            )

    async def _capture_live_image(self, notification: dict) -> Optional[bytes]:
        """Join the call through go2rtc and return one JPEG frame."""
        _LOGGER.info("Incoming call detected. Capturing live image via go2rtc.")
        room_id = notification.get(NOTIFICATION_ROOM_ID_KEY)
        socket_url = notification.get(NOTIFICATION_SOCKET_URL_KEY)
        try:
            await self._listener._ensure_valid_token()
        except Exception:  # noqa: BLE001 - reported, capture is skipped
            _LOGGER.exception("Could not get a FERMAX token for live capture.")
            return None
        auth_token = self._listener._oauth_token["access_token"]
        app_token = self._listener._device_id

        if not all([room_id, socket_url, auth_token, app_token]):
            _LOGGER.error("Missing required data for WebRTC call.")
            return None

        from .webrtc import async_get_go2rtc_frame

        return await async_get_go2rtc_frame(
            self.hass, room_id, socket_url, auth_token, app_token
        )

    async def _delayed_fetch_latest_image(self):
        """Wait a few seconds then fetch the latest image."""
        await asyncio.sleep(5)
        await self._fetch_latest_image()

    async def _fetch_image(self, photo_id: str):
        """Fetch a specific image from the API."""
        _LOGGER.debug("Fetching image for photoId: %s", photo_id)
        await self._listener._ensure_valid_token()
        access_token = self._listener._oauth_token["access_token"]
        image = await self._api.get_photo(access_token, photo_id)
        if image:
            self._image = image
            self.async_write_ha_state()

    async def _fetch_latest_image(self, *args):
        """Fetch the very latest image available from the call list."""
        _LOGGER.info("Fetching latest image...")
        try:
            await self._listener._ensure_valid_token()
            access_token = self._listener._oauth_token["access_token"]
            device_id = self._listener._device_id
            if not device_id: return
            photo_list = await self._api.async_get_photo_list(access_token, device_id)
            if photo_list and isinstance(photo_list, list) and photo_list[0].get(NOTIFICATION_PHOTO_ID_KEY):
                await self._fetch_image(photo_list[0][NOTIFICATION_PHOTO_ID_KEY])
        except Exception:
            _LOGGER.exception("Error fetching latest image.")

    async def async_camera_image(self, width: Optional[int] = None, height: Optional[int] = None) -> Optional[bytes]:
        """Return the current image."""
        return self._image
