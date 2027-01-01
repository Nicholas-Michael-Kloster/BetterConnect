"""Tests for BetterConnect YouTube preflight probe, SVG icon hygiene, and desktop entry packaging."""

from __future__ import annotations

import unittest
from pathlib import Path

from cpmcast.cpm_bridge import REPO_ROOT
from cpmcast.preflight import YOUTUBE_ENDPOINTS, probe_tls_endpoint


class TestBetterConnectApp(unittest.TestCase):
    def test_svg_icon_exists_and_has_zero_ellipses(self) -> None:
        svg = (REPO_ROOT / "assets" / "com.nuclide.betterconnect.svg").read_text(encoding="utf-8")
        self.assertIn("<svg", svg)
        self.assertNotIn("<ellipse", svg.lower())
        self.assertNotIn("\u2014", svg)

    def test_desktop_template_and_installer_present(self) -> None:
        dt = (REPO_ROOT / "assets" / "com.nuclide.betterconnect.desktop.in").read_text(encoding="utf-8")
        self.assertIn("Name=BetterConnect", dt)
        self.assertIn("Icon=com.nuclide.betterconnect", dt)
        self.assertIn("StartupWMClass=com.nuclide.betterconnect", dt)
        self.assertTrue((REPO_ROOT / "install.sh").exists())

    def test_preflight_endpoint_definitions_and_unreachable_handling(self) -> None:
        self.assertEqual(len(YOUTUBE_ENDPOINTS), 4)
        hosts = {h for _, h, _, _ in YOUTUBE_ENDPOINTS}
        self.assertIn("a.rtmps.youtube.com", hosts)
        self.assertIn("b.rtmps.youtube.com", hosts)
        self.assertIn("a.upload.youtube.com", hosts)
        self.assertIn("b.upload.youtube.com", hosts)
        # Verify failed connection degrades cleanly without throwing
        res = probe_tls_endpoint("bad", "127.0.0.1", 1, "Unreachable", timeout_sec=0.2)
        self.assertFalse(res.ok)
        self.assertTrue(len(res.error) > 0)


if __name__ == "__main__":
    unittest.main()
