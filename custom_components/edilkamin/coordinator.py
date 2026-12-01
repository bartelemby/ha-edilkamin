import asyncio
import time
from datetime import timedelta

import edilkamin
import httpx

from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import LOGGER

# Number of consecutive failed polls (3 min each) tolerated before the
# entities are flagged unavailable. In between, the last known data is kept so
# that a short cloud hiccup does not make the stove entity unavailable (HA
# silently skips service calls on unavailable entities).
MAX_CONSECUTIVE_FAILURES = 3

# The Cognito id_token lasts about 1 hour. Reuse it instead of running a full
# sign-in (SRP authentication, blocking) at every poll.
TOKEN_MAX_AGE = 45 * 60  # seconds


class EdilkaminCoordinator(DataUpdateCoordinator):
    """My custom coordinator."""

    def __init__(
        self,
        hass,
        username: str,
        password: str,
        mac_address: str,
    ) -> None:
        """Initialize my coordinator."""
        super().__init__(
            hass,
            LOGGER,
            # Name of the data. For logging purposes.
            name="Edilkamin updater",
            # Polling interval. Will only be polled if there are subscribers.
            update_interval=timedelta(seconds=180),
        )
        self._username = username
        self._password = password
        self._mac_address = mac_address

        self._token = None
        self._token_time = 0.0
        self._device_info = {}
        self._failures = 0

    async def refresh_token(self) -> str:
        """Login to refresh the token.

        sign_in() is a plain blocking function (pycognito), not @syncable,
        so it must run in the executor.
        """
        return await self.hass.async_add_executor_job(
            edilkamin.sign_in,
            self._username,
            self._password
        )

    async def async_renew_token(self) -> None:
        """Sign in again and store the new token."""
        self._token = await self.refresh_token()
        self._token_time = time.monotonic()

    async def async_ensure_token(self) -> None:
        """Make sure a reasonably fresh token is available."""
        if (
            self._token is None
            or time.monotonic() - self._token_time > TOKEN_MAX_AGE
        ):
            await self.async_renew_token()

    async def update(self) -> dict:
        """Get the latest data and update the relevant Entity attributes."""
        await self.async_ensure_token()
        try:
            return await edilkamin.device_info(self._token, self._mac_address)
        except httpx.HTTPStatusError as err:
            if err.response.status_code not in (401, 403):
                raise
            # Token rejected: sign in again and retry once
            await self.async_renew_token()
            return await edilkamin.device_info(self._token, self._mac_address)

    async def _async_update_data(self):
        """Fetch data from API endpoint.

        This is the place to pre-process the data to lookup tables
        so entities can quickly look up their data.
        """
        try:
            async with asyncio.timeout(20):
                data = await self.update()
        except Exception as err:  # pylint: disable=broad-except
            # (no bare "except:" so that task cancellation is not swallowed)
            self._failures += 1
            if self.data and self._failures < MAX_CONSECUTIVE_FAILURES:
                LOGGER.warning(
                    "Update failed (%d/%d), keeping last known data: %r",
                    self._failures, MAX_CONSECUTIVE_FAILURES, err)
                return self.data
            raise UpdateFailed(f"Error communicating with API: {err!r}") from err
        self._failures = 0
        return data

    def get_token(self):
        return self._token

    def get_mac(self):
        return self._mac_address
