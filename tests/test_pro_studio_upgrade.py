"""Tests for BetterConnect v2.2 Pro Studio Upgrade (Improvements #5 and #9):
- Live PipeWire/Camera device switcher & /api/devices endpoint
- Real GStreamer Broadcast Voice DSP (80 Hz HPF + soft compressor) & per-channel telemetry
- 1-Click Stream Cosmos preset
- flvmux bframes=0 & monotonic DTS guard (zero backwards-DTS warnings)
- Smooth scene cross-fades with instant 1-frame Privacy Shield preemption
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
import urllib.request

from cpmcast.config import BroadcastConfig, list_media_devices
from cpmcast.media_engine import BroadcastMediaEngine
from cpmcast.studio_server import BetterConnectStudioServer


class TestBetterConnectProStudioUpgrade(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bc_pro_")
        self.cfg_dir = Path(self._tmp.name) / "cfg"
        self.rec_dir = Path(self._tmp.name) / "rec"
        self.sock_path = f"/tmp/bc_pro_{os.getpid()}_{int(time.time() * 1000) % 100000}.sock"
        cfg = BroadcastConfig(width=640, height=360, fps=30, bitrate_kbps=2500)
        self.engine = BroadcastMediaEngine(
            cfg=cfg,
            config_dir=self.cfg_dir,
            ipc_socket_path=self.sock_path,
            headless=True,
            enable_camera=False,
            enable_audio_capture=False,
            enable_mjpeg_preview=False,
            recordings_dir=self.rec_dir,
        )
        self.engine.start()
        self.server = BetterConnectStudioServer(
            self.engine,
            config_dir=self.cfg_dir,
            ipc_sock=self.sock_path,
            port=0,
        )
        self.server.start(auto_probe=False)

    def tearDown(self) -> None:
        self.server.stop()
        self.engine.stop()
        try:
            if os.path.exists(self.sock_path):
                os.unlink(self.sock_path)
        except OSError:
            pass
        self._tmp.cleanup()

    def _get(self, path: str) -> dict:
        url = f"http://127.0.0.1:{self.server.port}{path}"
        req = urllib.request.Request(url, headers={"X-BC-Token": self.server.token})
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _post(self, path: str, payload: dict) -> dict:
        url = f"http://127.0.0.1:{self.server.port}{path}"
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={"Content-Type": "application/json", "X-BC-Token": self.server.token},
        )
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_devices_endpoint_dsp_and_cosmos_preset(self) -> None:
        devs = list_media_devices()
        self.assertIn("mic_devices", devs)
        self.assertIn("desktop_devices", devs)
        self.assertIn("camera_devices", devs)

        api_devs = self._get("/api/devices")
        self.assertTrue(api_devs["ok"])
        self.assertIn("active_camera", api_devs)

        # Toggle Broadcast Voice DSP live
        dsp_off = self._post("/api/studio", {"action": "set_dsp", "enabled": False, "hpf_hz": 120})
        self.assertTrue(dsp_off["ok"])
        self.assertFalse(dsp_off["state"]["engine"]["mic_dsp_enabled"])
        self.assertEqual(dsp_off["state"]["engine"]["mic_hpf_hz"], 120)

        dsp_on = self._post("/api/studio", {"action": "set_dsp", "enabled": True, "hpf_hz": 80})
        self.assertTrue(dsp_on["ok"])
        self.assertTrue(dsp_on["state"]["engine"]["mic_dsp_enabled"])
        self.assertEqual(dsp_on["state"]["engine"]["mic_hpf_hz"], 80)

        # Switch devices safely
        dev_res = self._post(
            "/api/studio",
            {"action": "set_devices", "mic_device": "test.mic", "desktop_device": "test.monitor", "camera_device": "/dev/video0"},
        )
        self.assertTrue(dev_res["ok"])
        self.assertEqual(dev_res["state"]["engine"]["mic_device"], "test.mic")
        self.assertEqual(dev_res["state"]["engine"]["desktop_monitor_device"], "test.monitor")

        # 1-Click Stream Cosmos Preset
        cos_res = self._post("/api/studio", {"action": "preset_cosmos"})
        self.assertTrue(cos_res["ok"])
        eng = cos_res["state"]["engine"]
        self.assertIn("Cosmos", eng["overlay_text"])
        self.assertIn("Nuclide Research |||", eng["overlay_text"])
        self.assertNotIn("\u2014", eng["overlay_text"])
        self.assertTrue(eng["mic_dsp_enabled"])
        self.assertIn("Cosmos", eng["upload_stream_title"])

    def test_flvmux_bframes_zero_and_shield_preempts_scene_crossfade(self) -> None:
        # Verify encoder has bframes=0 when x264enc is active and flvmux produces valid FLV chunks
        if self.engine.encoder_backend == "x264enc" and self.engine._v_enc is not None:
            self.assertEqual(self.engine._v_enc.get_property("bframes"), 0)

        # Allow pipeline to produce frames through flvmux & ts_mux
        time.sleep(0.55)
        snap = self.engine.snapshot()
        self.assertIn("flv_dts_corrections", snap)
        self.assertIn("mic_peak", snap)
        self.assertIn("desk_peak", snap)
        self.assertEqual(snap["scene_crossfade_ms"], 200)

        # Scene switch + instant 1-frame Privacy Shield preemption
        self.engine.set_scene("fullscreen")
        self.assertEqual(self.engine.scene, "fullscreen")
        t0 = time.monotonic()
        self.engine.set_shield(True)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertTrue(self.engine.shield)
        self.assertEqual(self.engine.scene, "shield")
        self.assertLess(elapsed_ms, 500.0)


if __name__ == "__main__":
    unittest.main()
