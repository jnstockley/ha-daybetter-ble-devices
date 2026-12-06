"""Own connection and retry work for one configuration entry."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from bleak.exc import BleakError

from .diagnostics import exception_summary

if TYPE_CHECKING:
    from collections.abc import Callable

    from daybetter_ble_client import DaybetterLedStrip
    from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
    from homeassistant.core import HomeAssistant

    from .models import DaybetterLedStripConfigEntry


_LOGGER = logging.getLogger(__name__)
_RECONNECT_INITIAL_DELAY = 5
_RECONNECT_MAX_DELAY = 60


class DaybetterConnection:
    """Coalesce reconnection attempts and stop them before disconnecting."""

    def __init__(self, device: DaybetterLedStrip) -> None:
        """Initialize an entry-scoped connection owner."""
        self.device = device
        self._task: asyncio.Task | None = None
        self._closed = False
        self._refresh_tasks: set[asyncio.Task] = set()

    async def async_update(self, info: BluetoothServiceInfoBleak) -> None:
        """Connect using HA's latest device without disrupting a live session."""
        if self._closed or self.device.connected or self._task is not None:
            return
        self._task = asyncio.current_task()
        try:
            await self.device.update_device(info.device, info.advertisement)
        finally:
            self._task = None

    def async_start_reconnect(
        self,
        hass: HomeAssistant,
        entry: DaybetterLedStripConfigEntry,
        last_service_info: Callable[[], BluetoothServiceInfoBleak | None],
    ) -> None:
        """Start a single reconnect task owned by the config entry."""
        if self._closed or self.device.connected or self._task is not None:
            return
        self._task = entry.async_create_background_task(
            hass,
            self._async_reconnect(last_service_info),
            "Daybetter reconnect",
            eager_start=False,
        )

    async def _async_reconnect(
        self, last_service_info: Callable[[], BluetoothServiceInfoBleak | None]
    ) -> None:
        """Retry while HA knows a connectable route, even without callback updates."""
        delay = _RECONNECT_INITIAL_DELAY
        last_failure = None
        try:
            while (info := last_service_info()) is not None:
                try:
                    await self.device.update_device(info.device, info.advertisement)
                except Exception as err:  # noqa: BLE001 - client propagates platform causes
                    failure = exception_summary(err)
                    if failure != last_failure:
                        _LOGGER.warning("Daybetter reconnect failed (%s)", failure)
                    last_failure = failure
                if self.device.connected:
                    return
                await asyncio.sleep(delay)
                delay = min(2 * delay, _RECONNECT_MAX_DELAY)
        finally:
            self._task = None

    async def async_refresh_state(self) -> None:
        """Track status reads so unload can cancel them before disconnecting."""
        if self._closed:
            raise BleakError("Daybetter connection is closed")
        task = asyncio.current_task()
        self._refresh_tasks.add(task)
        try:
            await self.device.async_refresh_state()
        finally:
            self._refresh_tasks.discard(task)

    async def async_close(self) -> None:
        """Cancel and await pending setup before releasing the BLE connection."""
        self._closed = True
        tasks = set(self._refresh_tasks)
        if self._task is not None:
            tasks.add(self._task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.device.disconnect()
