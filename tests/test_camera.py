"""Verify live capture, photo refresh timing and the ring-sensor signal."""

import asyncio
from unittest.mock import AsyncMock, patch

from tests.helpers import IntegrationTestCase


class CameraTests(IntegrationTestCase):
    def setUp(self):
        super().setUp()
        self.listener = self.make_listener()
        self.listener._ensure_valid_token = AsyncMock()
        self.listener._api.get_photo = AsyncMock(return_value=b"photo")
        self.listener._api.async_get_photo_list = AsyncMock(
            return_value=[{"photoId": "latest"}]
        )
        self.camera = self.attach_entity(
            self.modules.camera.FermaxDoorbellCamera(self.listener, self.entry)
        )
        self.camera._api = self.listener._api
        self.notification = {"RoomId": "room", "SocketUrl": "https://signal.invalid"}
        self.capture = self.enterContext(
            patch.object(
                self.modules.webrtc, "async_get_go2rtc_frame",
                new_callable=AsyncMock, return_value=b"live",
            )
        )

    def image_done_signals(self):
        send = self.modules.camera.async_dispatcher_send
        return [
            item for item in send.call_args_list
            if item.args[1:] == ("fermax_duoxme_call_image_done_existing-entry",)
        ]

    async def test_successful_live_capture_replaces_image_without_fetching_photo(self):
        await self.camera._handle_incoming_call(self.notification)

        self.capture.assert_awaited_once_with(
            self.hass, "room", "https://signal.invalid", "test-access", "test-device"
        )
        self.assertEqual(self.camera._image, b"live")
        self.listener._api.async_get_photo_list.assert_not_awaited()
        self.camera.async_write_ha_state.assert_called_once()
        self.assertEqual(len(self.image_done_signals()), 1)

    async def test_live_failure_keeps_image_and_still_releases_ring_sensor(self):
        self.camera._image = b"previous"
        self.capture.return_value = None
        with self.assertLogs(self.modules.camera.__name__, level="WARNING"):
            await self.camera._handle_incoming_call(self.notification)
        self.assertEqual(self.camera._image, b"previous")
        # Fetching now would only return the previous visitor's photo.
        self.listener._api.async_get_photo_list.assert_not_awaited()
        self.capture.reset_mock()
        with self.assertLogs(self.modules.camera.__name__, level="ERROR"):
            await self.camera._handle_incoming_call({})
        self.capture.assert_not_awaited()

        self.capture.side_effect = RuntimeError("go2rtc crashed")
        with self.assertRaises(RuntimeError):
            await self.camera._handle_incoming_call(self.notification)
        self.assertEqual(len(self.image_done_signals()), 3)

    async def test_failed_photo_refresh_does_not_erase_live_image(self):
        self.camera._image = b"previous-live-frame"
        self.listener._api.get_photo.return_value = None
        await self.camera._fetch_latest_image()

        self.listener._api.get_photo.assert_awaited_once_with("test-access", "latest")
        self.assertEqual(self.camera._image, b"previous-live-frame")
        self.camera.async_write_ha_state.assert_not_called()

    async def test_photo_is_fetched_only_after_call_end(self):
        self.camera._handle_incoming_call = AsyncMock()
        self.camera._delayed_fetch_latest_image = AsyncMock()
        notification = {"FermaxNotificationType": "Call"}
        for kind in ("Call", "CallAttend", "DeviceInfo", None, "CallEnd"):
            self.camera._handle_notification(
                notification if kind == "Call" else {"FermaxNotificationType": kind}
            )
        await asyncio.gather(*self.tasks)

        self.camera._handle_incoming_call.assert_awaited_once_with(notification)
        self.camera._delayed_fetch_latest_image.assert_awaited_once()

    async def test_disabled_live_capture_does_not_join_or_fetch_on_ring(self):
        self.entry.options["enable_live_snapshot"] = False
        self.camera._delayed_fetch_latest_image = AsyncMock()
        self.camera._handle_notification({"FermaxNotificationType": "Call"})
        await asyncio.gather(*self.tasks)
        self.assertEqual(self.tasks, [])
        self.capture.assert_not_awaited()
        self.camera._delayed_fetch_latest_image.assert_not_awaited()

    async def test_delayed_refresh_waits_before_querying_api(self):
        self.camera._fetch_latest_image = AsyncMock()
        with patch.object(
            self.modules.camera.asyncio, "sleep", new_callable=AsyncMock
        ) as sleep:
            await self.camera._delayed_fetch_latest_image()
        sleep.assert_awaited_once_with(5)
        self.camera._fetch_latest_image.assert_awaited_once()
