# BetterConnect (CPM-CAST 2.2)

**Nuclide Research |||**

**BetterConnect 2.2** is a native Linux desktop broadcast workbench (`GTK3 + WebKit2GTK 4.1` Obsidian Optical Studio) backed by a deterministic 64K ISO C99 Z80 CP/M 2.2 control kernel (`CPM-CAST 2.2`). Every UI control and terminal command dispatches an assembled `0x0100` Drive `A:` `.COM` binary over `AF_UNIX` NDJSON BIOS IPC ports (`0x40..0x4C`) to drive a continuous-clock `1080p30` Wayland/PipeWire compositor, immediate one-click live streaming directly to your **Upload** account (CMAF fMP4 HLS + automatic VOD archiving), active-active Primary + Backup YouTube RTMPS and pure-RAM HLS HTTPS PUT transports, zero-extra-CPU local `.ts` recording, and a 1-frame `F12` Privacy Shield.

## 1. Systems Architecture & Reliability Guarantees

Single-socket desktop broadcasters commonly fail live technical streams in three ways:
1. A transient wireless or ISP drop tears down the sole RTMP socket and stalls the encoder clock.
2. Switching windows, toggling webcam picture-in-picture, or changing audio routing introduces PTS/DTS discontinuities or lets low-light camera exposure drag stream framerate below `30 fps`.
3. Password managers, `.env` files, or desktop notification banners appear on air when no runtime isolation boundary is enforced.

**BetterConnect 2.2** addresses all three at the systems level:
- **One-Click Direct Live Streaming to Upload (`Go Live · Upload` / `A:LIVE.COM`):** Selecting **Go Live** dispatches `LIVE UPLOAD` (`BC_CMD_LIVE_UPLOAD = 0x1E`, port `0x46` mode `4`) to start an authenticated broadcast on your linked Upload account (`POST /api/v1/live/start` -> `TsVideoKeyframeTracker` PAT+PMT+IDR aligned 2.0s `PUT /api/v1/live/{id}/segment` -> `POST /api/v1/live/{id}/end`, plus automatic `POST /api/v1/live/{id}/resume` recovery). Link an Upload API key (`0600` `upload.key`), claim a one-time 6-char Upload Pair Code, create a channel in Connect, or auto-link a local loopback Upload channel on first click; completed live broadcasts archive automatically to permanent VOD with synchronized Chat Replay and SHA-384 receipts.
- **Studio Live Loop (`Chat`, On-Air Pinning, `Clip 30s`, Public Tunnel + QR):** Monitor and reply to Upload live chat right inside BetterConnect's **Chat** tab, click **Pin On-Air** to composite viewer comments onto the live `1080p30` Cairo broadcast feed (auto-dodging PiP and Privacy Shield), click **Clip 30s** or run `A>CLIP` (`BC_CMD_CLIP = 0x1F`) to publish the last 30 seconds from an in-RAM MPEG-TS GOP ring buffer straight to Upload VOD while remaining on air, and toggle a managed `cloudflared` share tunnel (`A>TUNNEL`, `BC_CMD_TUNNEL = 0x20`) with a pure-SVG zero-CDN QR code (`/api/upload/qr.svg`).
- **Deterministic Synchronous Control Kernel (Z80 CP/M 2.2):** Every command executes a real assembled Z80 `.COM` binary inside a loop-bounded ISO C99 Z80 emulator (`c_src/z80.c`, `c_src/cpm_bios.c`, `c_src/cpm_main.c`) with a hard instruction-step watchdog and key-aware JSON telemetry projection (`pre(state)` snapshot registers).
- **4-Endpoint YouTube TLS Preflight (`Test RTT` / `betterconnect probe` / `A:PROBE.COM`):** Probes `a.rtmps.youtube.com`, `b.rtmps.youtube.com`, `a.upload.youtube.com`, and `b.upload.youtube.com` concurrently over TLS 1.2/1.3, reporting separated TCP + TLS RTT, active cipher suite, and bitrate/protocol guidance.
- **Active-Active Dual-Path Ingest & Late-Start Header Replay:** A single closed-GOP CBR encode pass (`1080p30`, exact `2.00s` IDR keyframes, AAC-LC `48 kHz` `128 kbps`) feeds Primary + Backup endpoints concurrently over isolated auto-reconnecting **RTMPS** (`a.rtmps.youtube.com` + `b.rtmps.youtube.com?backup=1`) or pure-RAM IDR-aligned **HLS HTTPS PUT** (`copy=0` + `copy=1`). Cached FLV sequence headers (`FLV` + `onMetaData` + AVC/AAC tags) replay automatically on late RTMPS start without dropping initial frames, and telemetry tracks active Primary/Backup throughput and grounded RTMPS connect latency without dropping reported `kbps` to zero during failover.
- **Hardware / Software Encoder Probing (`detect_video_encoder`):** Probes VA-API H.264 elements (`vah264enc`, `vaapih264enc`) in an isolated NV12 `PLAYING` test pipeline and falls back deterministically to multi-threaded `x264enc` (`superfast`, `zerolatency`, CBR) when host VA-API drivers are absent, reporting `encoder_backend` and `encoder_hw` telemetry.
- **Continuous-Clock `1080p30` Media Engine:** Native `I420` GStreamer compositor anchored to an always-live standby canvas and `48 kHz` stereo silence floor, with dedicated leaf mutexes (never held across GStreamer state transitions or transport `.join()` calls), safe `Gst.ElementFactory.make` camera PiP construction, and non-blocking Wayland `xdg-desktop-portal` window selection plus `PersistMode=2` source restoration (`Restore Source`).
- **Obsidian Optical Studio UI (`com.nuclide.betterconnect`):** Strict-CSP (`style-src 'self'`, `script-src 'self'`, `form-action 'none'`, `object-src 'none'`, `frame-ancestors 'none'`) loopback HTTP/MJPEG console (`127.0.0.1`, per-launch `secrets.token_urlsafe` auth, `Host`/`Origin` verification, `X-Frame-Options: DENY`, `Cross-Origin-Resource-Policy: same-origin`). Supports responsive `1440x900` desktop and `390x844` mobile layouts, `ResizeObserver` telemetry sparkline, MJPEG reconnect backoff, `Standby / Screen + PiP / Full Screen / Shield Slate` scene presets, explicit stream key kind selection (`default | rtmps | hls`), and `0%..150%` PipeWire gain sliders.
- **Mono Privacy Firewall & `0600` Key Vault:** Enforces `O_NOFOLLOW` and symlink rejection on all key/config/rule files, rejects CRLF/NUL/control/whitespace characters in stream keys, locks GNOME Do Not Disturb while live, blocks `.env` / credential / password-manager exposures, audits `os.environ` (`zero_env_key_leak`) alongside `/proc/self/cmdline` (`zero_argv_key_leak`), and loads user-defined patterns from `~/.config/cpm-cast/privacy_rules.json` (mode `0600`).

```text
+-----------------------------------------------------------------------+
|  BETTERCONNECT 2.2 DESKTOP APP (GTK3 + WebKit2GTK 4.1 Obsidian UI)    |
|  Scene Presets | 4-POP TLS Probe | Live MJPEG + Sparkline | Key Vault |
+----------------------------------+------------------------------------+
                                   | Dispatches Drive A: .COM commands
                                   v
+-----------------------------------------------------------------------+
|  Z80 CPU + CP/M 2.2 KERNEL (ISO C99: c_src/z80.c, c_src/cpm_bios.c)   |
|  Page 0 (0x0000 BIOS, 0x0005 BDOS, 0x005C FCB, 0x0080 DMA)            |
|  16 Drive A: .COM Binaries -> AF_UNIX NDJSON BIOS Ports (0x40..0x4C)  |
+----------------------------------+------------------------------------+
                                   | AF_UNIX NDJSON IPC
                                   v
+-----------------------------------------------------------------------+
|  CONTINUOUS-CLOCK MEDIA ENGINE (GStreamer + PipeWire + I420)          |
|  Wayland Portal (PersistMode=2) | Safe v4l2src PiP | Audio Mixer      |
|  Encode-Once: VA-API / x264 CBR 1080p30 (2.00s IDR) + AAC-LC 48 kHz   |
+------------------+-------------------+---------------+----------------+
                   |                   |               |
                   v                   v               v
+-------------------------+ +-------------------+ +---------------------+
| YOUTUBE HLS PUT DUAL    | | YOUTUBE RTMPS     | | LOCAL .TS ARCHIVE   |
| copy=0 + copy=1 RAM PUT | | Pri + Bak + FLV   | | Zero-reencode MPEG- |
| Retry + rolling m3u8    | | header replay     | | TS tee (~/Videos)   |
+-------------------------+ +-------------------+ +---------------------+
```

## 2. One-Command Install & CLI

```bash
git clone https://github.com/Nicholas-Michael-Kloster/BetterConnect.git
cd BetterConnect
./install.sh
```

Launch **BetterConnect 2.2** from the desktop launcher or terminal:

```bash
betterconnect              # Open BetterConnect 2.2 native desktop workbench
betterconnect --version    # Print BetterConnect 2.2.0 (CPM-CAST 2.2) [Nuclide Research |||]
betterconnect upload status  # Verify Upload server reachability & linked account
betterconnect upload connect # Link an existing Upload API key (0600, O_NOFOLLOW)
betterconnect probe        # Measure live TCP/TLS RTT & cipher across 4 YouTube POPs
betterconnect key set      # Save Upload or YouTube stream key securely (0600, O_NOFOLLOW)
betterconnect doctor       # Verify kernel, 16 .COMs, GStreamer, encoder, PipeWire, TLS & Mono audit
betterconnect shell        # Open interactive Z80 CP/M 2.2 A> broadcast console
betterconnect exec STATUS  # Run one Drive A: .COM binary against the live media engine
```

*(Alias `cpm-cast` remains installed and equivalent.)*

## 3. Drive A: 16 Assembled Z80 `.COM` Commands

| CP/M Command | Binary | BIOS Port / Action |
| :--- | :--- | :--- |
| `DIR` | `A:DIR.COM` | List all 16 assembled Drive `A:` `.COM` binaries |
| `STATUS` | `A:STATUS.COM` | Read BIOS ports `0x41..0x4C` (`STATUS`, `EXT_STATUS`, `PIP_STATE`) and format telemetry in Z80 code |
| `WINDOW` | `A:WINDOW.COM` | Trigger non-blocking Wayland `xdg-desktop-portal` ScreenCast picker (`PersistMode=2`) |
| `LIVE [UPLOAD\|RTMPS\|HLS\|DUAL]` | `A:LIVE.COM` | Lock GNOME DND and start Upload Live (default) or dual-path YouTube Live broadcast |
| `STOP` | `A:STOP.COM` | Flush `#EXT-X-ENDLIST` / RTMPS EOS, stop broadcast, and restore GNOME DND |
| `CLIP [title]` | `A:CLIP.COM` | Snapshot last 30s MPEG-TS GOP ring buffer to disk + publish instant highlight VOD (`0x1F`) |
| `TUNNEL [ON\|OFF\|STATUS]` | `A:TUNNEL.COM` | Start, stop, or inspect managed `cloudflared` quick share tunnel & QR link (`0x20`) |
| `REC [ON\|OFF\|STATUS]` | `A:REC.COM` | Start, stop, or inspect zero-reencode local `.ts` broadcast recording (`0x18..0x1A`) |
| `PIP [TL\|TR\|BL\|BR] [S\|M\|L]` | `A:PIP.COM` | Configure webcam PiP corner and size (`0x1B`), or read latched port `0x4C` state |
| `PROBE` | `A:PROBE.COM` | Run bounded 4-POP YouTube TLS RTT preflight via BIOS command `0x1C` |
| `SHIELD [ON\|OFF\|TOGGLE]` | `A:SHIELD.COM` | Engage or release 1-frame Privacy Shield slate + audio mute + camera LED off |
| `MIXER <mode>` | `A:MIXER.COM` | `MIC ON\|OFF`, `DESK ON\|OFF`, `CAM ON\|OFF`, `SILENT`, or `ALL` |
| `YT [FAILOVER]` | `A:YT.COM` | Report Primary/Backup ingest status & RTT, or trigger live failover re-anchor |
| `AUDIT` | `A:AUDIT.COM` | Run Mono Privacy Firewall, `os.environ` hygiene, and `0600` key-vault audit |
| `OVERLAY <text\|ON\|OFF>` | `A:OVERLAY.COM` | Update or toggle live `BetterConnect \| Nuclide Research \|\|\|` lower-third ticker |
| `HELP` | `A:HELP.COM` | Print Drive `A:` CP/M command reference via BDOS Function 9 |

### Z80 BIOS I/O Port Map (`0x40..0x4C`)

- `0x40` (`OUT`): `PORT_BC_CMD` (`0x01..0x20`, including `0x18..0x1A` `REC_*`, `0x1B` `PIP_LAYOUT`, `0x1C` `PROBE`, `0x1D` `RESTORE_WINDOW`, `0x1E` `LIVE_UPLOAD`, `0x1F` `CLIP`, `0x20` `TUNNEL`)
- `0x41` (`IN`): `PORT_BC_STATUS` (`LIVE`, `SHIELD`, `MIC`, `DESK`, `CAM`, `PRIMARY_OK`, `BACKUP_OK`, `GUARD_TRIP`)
- `0x42..0x47` (`IN`): `PORT_BC_FPS`, `PORT_BC_KBPS_LO/HI`, `PORT_BC_DROPPED`, `PORT_BC_TRANSPORT`, `PORT_BC_AUDIO_PEAK`
- `0x48` (`IN`) / `0x49` (`OUT`) / `0x4A` (`OUT`): `PORT_BC_RESP_BYTE`, `PORT_BC_ARG_BYTE`, `PORT_BC_LATCH_DMA`
- `0x4B` (`IN`): `PORT_BC_EXT_STATUS` (`bit0=RECORDING`, `bit1=DND_LOCKED`, `bit2=VAULT_READY`, `bit3=ENCODER_HW`, `bit4=SCREEN_ATTACHED`)
- `0x4C` (`IN`): `PORT_BC_PIP_STATE` (`bits0..1=corner 0..3`, `bits2..3=size 0..2`, default `0x07` for `BR|MD`)

## 4. Privacy Guard Custom Rules (`privacy_rules.json`)

Default patterns cover password managers (`keepassxc`, `1password`, `bitwarden`, `seahorse`, `pinentry`), key/credential paths (`id_ed25519`, `id_rsa`, `credentials.json`, `client_secret`, `aws/credentials`, `.netrc`, `.npmrc`, `service-account`, `gnupg`, `.env`), and stream key vaults. Add custom patterns in `~/.config/cpm-cast/privacy_rules.json` (mode `0600`, non-symlink):

```json
{
  "patterns": [
    "internal-staging-token",
    "private-notes.md"
  ]
}
```

## 5. Verification & Scope Boundaries

```bash
make test
```

Runs the complete test suite across all 7 modules (`tests/test_z80_cpm.py`, `tests/test_transport_and_guard.py`, `tests/test_media_pipeline.py`, `tests/test_security_and_server.py`, `tests/test_betterconnect_app.py`, `tests/test_upload_live_integration.py`, `tests/test_phase1_studio_loop.py`, and `tests/test_acceptance_e2e.py`), compiling `bin/cpm-kernel` with `-std=c99 -O2 -Wall -Wextra -Werror -pedantic` and assembling all 16 Drive `A:` `.COM` binaries.

- Intel VA-API hardware offload requires `intel-media-va-driver` on the host; when unavailable, BetterConnect uses multi-threaded `x264enc` (`superfast`, `zerolatency`, CBR) at `1920x1080` `30 fps`.
- YouTube requires one-time channel verification (plus a 24-hour activation period on new channels) before accepting live RTMP/HLS ingest.
- Open computational research tooling only (`advisory_only=True`, `clinical_action_authorized=False`, `cure_claim=False`, `wet_lab_validation_required=True`, `sentience_claimed=False`, `zoe_clone_claimed=False`, `l5_agi_qualified=False`).
