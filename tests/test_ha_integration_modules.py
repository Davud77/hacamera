"""Smoke tests for all Home Assistant 2026.12+ platform modules and flows."""
from __future__ import annotations

import unittest

from tests.ha_stubs import install_stubs

install_stubs()

from custom_components.adaptive_cam_bridge import (  # noqa: E402
    binary_sensor,
    camera,
    config_flow,
    coordinator,
    select,
    sensor,
    switch,
    yandex_bridge,
)


class TestHaIntegrationModules(unittest.TestCase):
    def test_all_platforms_import_cleanly(self) -> None:
        for mod in (binary_sensor, camera, config_flow, coordinator, select, sensor, switch, yandex_bridge):
            self.assertTrue(hasattr(mod, "__name__"))

    def test_options_flow_uses_modern_ha_2026_signature(self) -> None:
        # HA Core 2025.12+ / 2026.12 forbids overriding __init__(config_entry) on OptionsFlow
        flow_cls = config_flow.AdaptiveCamBridgeOptionsFlow
        self.assertNotIn("__init__", flow_cls.__dict__)
        inst = config_flow.AdaptiveCamBridgeConfigFlow.async_get_options_flow(object())
        self.assertIsInstance(inst, flow_cls)

    def test_http_views_do_not_conflict_with_aiohttp_cors(self) -> None:
        # HA's allow_cors registers OPTIONS automatically when cors_allowed_origins is configured
        for view_cls in (
            yandex_bridge.YandexMasterPlaylistView,
            yandex_bridge.HlsVariantPlaylistView,
            yandex_bridge.HlsSegmentView,
            yandex_bridge.StreamTsView,
            yandex_bridge.AdaptiveSnapshotView,
        ):
            self.assertFalse(hasattr(view_cls, "options"))


if __name__ == "__main__":
    unittest.main()
