"""Update platform for Bitaxe integration."""


import logging
import re
from datetime import timedelta
from typing import Any

import aiohttp
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN
from .coordinator import BitaxeConfigEntry, BitaxeDataUpdateCoordinator
from .entity import BitaxeEntity

_LOGGER = logging.getLogger(__name__)

FIRMWARE_SCAN_INTERVAL = timedelta(hours=6)

# GitHub repositories publishing the firmware releases
FIRMWARE_REPO_ESP_MINER = "bitaxeorg/ESP-Miner"
FIRMWARE_REPO_NERDQAXE = "shufps/ESP-Miner-NerdQAxePlus"
FIRMWARE_REPO_NERDOS = "shufps/nerd-os-rs"
GITHUB_API = "https://api.github.com/repos"
GITHUB_HEADERS = {"Accept": "application/vnd.github+json"}

# hass.data key holding one release coordinator per repository, shared by all miners
DATA_FIRMWARE = f"{DOMAIN}_firmware"


def _firmware_repo(data: dict[str, Any]) -> str:
    """Return the firmware repository matching the device."""
    # Only the NerdQAxe firmware lines report a deviceModel: the C++ line (1.x)
    # and its Rust successor NerdOS (2.x, reports miningState)
    if "deviceModel" in data:
        major = re.match(r"v?(\d+)\.", str(data.get("version") or ""))
        if "miningState" in data or (major is not None and int(major.group(1)) >= 2):
            return FIRMWARE_REPO_NERDOS
        return FIRMWARE_REPO_NERDQAXE
    return FIRMWARE_REPO_ESP_MINER


class BitaxeFirmwareCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Class to fetch the latest firmware release from GitHub."""

    def __init__(self, hass: HomeAssistant, repo: str) -> None:
        """Initialize."""
        self.repo = repo
        super().__init__(
            hass,
            _LOGGER,
            config_entry=None,
            name=f"{DOMAIN} firmware {repo}",
            update_interval=FIRMWARE_SCAN_INTERVAL,
        )

    async def _async_get(self, url: str) -> Any:
        """Get a GitHub API answer, None if it doesn't exist."""
        session = async_get_clientsession(self.hass)
        async with session.get(
            url, headers=GITHUB_HEADERS, timeout=aiohttp.ClientTimeout(total=10)
        ) as response:
            if response.status == 404:
                return None
            response.raise_for_status()
            return await response.json()

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch the latest stable release.

        While a repository has only pre-releases (NerdOS before 2.0.0) there
        is no latest release; the newest pre-release counts then.
        """
        try:
            data = await self._async_get(f"{GITHUB_API}/{self.repo}/releases/latest")
            if data is None:
                releases = await self._async_get(f"{GITHUB_API}/{self.repo}/releases?per_page=10")
                data = next(
                    (
                        release
                        for release in (releases if isinstance(releases, list) else [])
                        if isinstance(release, dict) and not release.get("draft")
                    ),
                    None,
                )
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            raise UpdateFailed(f"Error fetching {self.repo} release: {err}") from err
        if not isinstance(data, dict) or not data.get("tag_name"):
            raise UpdateFailed(f"Unexpected release data for {self.repo}")
        return data


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BitaxeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Bitaxe update entity based on a config entry."""
    coordinator = entry.runtime_data
    if "version" not in coordinator.snapshot:
        return

    repo = _firmware_repo(coordinator.snapshot)
    firmware_coordinators = hass.data.setdefault(DATA_FIRMWARE, {})
    if (firmware := firmware_coordinators.get(repo)) is None:
        firmware = firmware_coordinators[repo] = BitaxeFirmwareCoordinator(hass, repo)
        # A GitHub outage must not block setup; the entity stays unknown until it recovers
        await firmware.async_refresh()

    async_add_entities([BitaxeFirmwareUpdate(coordinator, firmware)])


class BitaxeFirmwareUpdate(BitaxeEntity, UpdateEntity):
    """Firmware update entity, informational only (install through AxeOS)."""

    _attr_translation_key = "firmware"
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = UpdateEntityFeature.RELEASE_NOTES

    def __init__(
        self,
        coordinator: BitaxeDataUpdateCoordinator,
        firmware: BitaxeFirmwareCoordinator,
    ) -> None:
        """Initialize the update entity."""
        super().__init__(coordinator, "firmware")
        self._firmware = firmware
        self._attr_title = firmware.repo.split("/")[1]

    async def async_added_to_hass(self) -> None:
        """Also refresh the state when a new release is fetched."""
        await super().async_added_to_hass()
        self.async_on_remove(self._firmware.async_add_listener(self._handle_coordinator_update))

    @property
    def installed_version(self) -> str | None:
        """Return the firmware version running on the miner."""
        return (self.coordinator.data or {}).get("version")

    @property
    def latest_version(self) -> str | None:
        """Return the latest released firmware version."""
        return (self._firmware.data or {}).get("tag_name")

    @property
    def release_url(self) -> str | None:
        """Return the URL of the latest release."""
        return (self._firmware.data or {}).get("html_url")

    async def async_release_notes(self) -> str | None:
        """Return the release notes of the latest release."""
        return (self._firmware.data or {}).get("body")
