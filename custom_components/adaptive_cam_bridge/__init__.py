"""Adaptive Cam Bridge integration for Home Assistant (Yandex Smart Home + Apple HKSV)."""
from __future__ import annotations

import logging
import os
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
import voluptuous as vol

from .const import CONF_YANDEX_ENABLED, DOMAIN, FRONTEND_BASE_PATH, PLATFORMS, STREAM_MODES
from .coordinator import AdaptiveCamCoordinator
from .yandex_bridge import register_http_views
from .yandex_skill import async_load_yandex_skill_state, async_publish_yandex_skill_notification

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Set up global HTTP views, frontend card static path, and services."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    domain_data.setdefault("coordinators", {})

    register_http_views(hass)
    await _async_register_frontend_card(hass)
    _register_services(hass)
    return True


async def _async_register_frontend_card(hass: HomeAssistant) -> None:
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get("frontend_registered"):
        return
    card_dir = os.path.join(os.path.dirname(__file__), "frontend")
    if os.path.isdir(card_dir) and hasattr(hass.http, "async_register_static_paths"):
        try:
            from homeassistant.components.http import StaticPathConfig  # type: ignore

            await hass.http.async_register_static_paths(
                [StaticPathConfig(FRONTEND_BASE_PATH, card_dir, cache_headers=False)]
            )
            domain_data["frontend_registered"] = True
        except Exception as err:
            _LOGGER.debug("Static path registration skipped: %s", err)


def _register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, "refresh_streams"):
        return

    def _iter_targets(call: ServiceCall) -> list[AdaptiveCamCoordinator]:
        coords: dict[str, AdaptiveCamCoordinator] = hass.data[DOMAIN]["coordinators"]
        entry_id = call.data.get("entry_id")
        if entry_id and entry_id in coords:
            return [coords[entry_id]]
        return list(coords.values())

    async def handle_refresh_streams(call: ServiceCall) -> None:
        for coord in _iter_targets(call):
            await coord.async_refresh_streams()

    async def handle_switch_tier(call: ServiceCall) -> None:
        mode = call.data["stream_mode"]
        for coord in _iter_targets(call):
            coord.engine.set_stream_mode(mode, reason="service_call")
            coord._notify_stream_updated()

    async def handle_trigger_motion(call: ServiceCall) -> None:
        active = bool(call.data.get("active", True))
        for coord in _iter_targets(call):
            coord.set_motion_state(active, source="service_call")

    hass.services.async_register(
        DOMAIN,
        "refresh_streams",
        handle_refresh_streams,
        schema=vol.Schema({vol.Optional("entry_id"): str}),
    )
    hass.services.async_register(
        DOMAIN,
        "switch_tier",
        handle_switch_tier,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): str,
                vol.Required("stream_mode"): vol.In(STREAM_MODES),
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        "trigger_motion",
        handle_trigger_motion,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): str,
                vol.Optional("active", default=True): bool,
            }
        ),
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Adaptive Cam Bridge from a config entry."""
    merged_config = {**entry.data, **entry.options}
    coordinator = AdaptiveCamCoordinator(hass, entry.entry_id, merged_config)
    entry.runtime_data = coordinator
    hass.data.setdefault(DOMAIN, {}).setdefault("coordinators", {})[entry.entry_id] = coordinator

    await coordinator.async_start()
    await async_load_yandex_skill_state(hass)
    if merged_config.get(CONF_YANDEX_ENABLED, True) and not hass.data[DOMAIN].get("yandex_skill_notified"):
        hass.data[DOMAIN]["yandex_skill_notified"] = True
        await async_publish_yandex_skill_notification(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    coord: AdaptiveCamCoordinator | None = hass.data.get(DOMAIN, {}).get("coordinators", {}).pop(
        entry.entry_id, None
    )
    if coord is not None:
        await coord.async_stop()
    return unload_ok
