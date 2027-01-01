# BetterConnect

**Nuclide Research |||**

**BetterConnect** is a native Linux desktop broadcast application (`WebKit2GTK 4.1` Obsidian Optical Studio) and CP/M-80 Broadcast Operating System (`CPM-CAST 2.2`) built to connect to YouTube Live more reliably than single-socket studio tools. Every live command runs through a deterministic 64K ISO C99 Z80 CP/M 2.2 control kernel (`0x0100` Drive `A:` `.COM` binaries -> `AF_UNIX` BIOS ports `0x40..0x4A`) driving a locked `1080p30` Wayland/PipeWire compositor, active-active Primary + Backup YouTube RTMPS and pure-RAM HLS HTTPS PUT transports, zero-extra-CPU local `.ts` archive recording, and a 1-frame `F12` Privacy Shield.

## 1. Why BetterConnect Connects Better

Standard single-socket desktop broadcasters fail live engineering streams in three concrete ways:
1. A transient Wi-Fi or ISP blip drops the lone RTMP socket and stalls the capture/encoder clock.
2. Switching windows, toggling webcam PiP, or toggling audio inputs introduces PTS/DTS timestamp hitches or drags framerate down in low light.
3. No built-in runtime privacy guard stops password managers, `.env` files, or OS notifications from leaking live on air.

**BetterConnect** solves all three by design:
- **Live 4-Endpoint YouTube Preflight (`Test Connection` / `betterconnect probe`):** Probes `a.rtmps.youtube.com`, `b.rtmps.youtube.com`, `a.upload.youtube.com`, and `b.upload.youtube.com` concurrently over TLS before going live, reporting exact RTT and recommended bitrate/protocol.
- **Active-Active Dual YouTube Ingest:** One CBR encode pass (`1080p30`, exact `2.00s` closed GOP IDR keyframes, AAC-LC 48 kHz 128 kbps) feeds **both Primary and Backup** YouTube endpoints simultaneously over isolated auto-reconnecting **RTMPS** (`a.rtmps.youtube.com` + `b.rtmps.youtube.com?backup=1`) or pure-RAM IDR-aligned **HLS HTTPS PUT** (`copy=0` + `copy=1`, rolling 5-segment `media.m3u8`, zero disk segment writes).
- **Locked `1080p30` Continuous Master Clock:** Native `I420` compositor anchored to an always-live canvas and 48 kHz stereo silence floor, with a decoupled `/dev/video0` webcam feeder so low-light camera exposure never drags the stream below `30 fps` and turning the camera off physically shuts off the camera LED.
- **1-Frame `F12` Privacy Shield & Mono Firewall:** Wayland `xdg-desktop-portal` ScreenCast isolates only selected windows; GNOME Do Not Disturb locks automatically while live; YouTube Stream Keys stay inside `~/.config/cpm-cast/` (`0600`, zero `/proc/cmdline` exposure); and pressing `F12` (or tripping the sensitive-process watchdog) engages a full Obsidian slate, closes the camera, and mutes audio in one frame without dropping YouTube.
- **Obsidian Optical Studio UI (`com.nuclide.betterconnect`):** Built on the `nuclide-research.com` `v62` design system (`#000000` Obsidian canvas, `#0A0D14` smoked-glass surfaces, bundled OFL `Google Sans Flex` + `JetBrains Mono` tabular-nums, `31fr : 19fr` Golden Ratio layout, Rule-of-3 `Connect | Studio | CP/M` tabs, live loopback MJPEG monitor with frosted glass HUD pills, real-time 60-second bitrate & audio sparkline, live `0%..150%` Mic/Desktop gain sliders, 4-corner `S/M/L` Webcam PiP placement pad, and 1-click zero-extra-CPU local `.ts` broadcast archive recording into `~/Videos/BetterConnect/`).
- **Genuine ISO C99 Z80 CP/M 2.2 Control Plane:** Every GUI button and terminal command executes a real assembled Z80 `.COM` binary under a hard step watchdog.

## 2. Architecture

```text
+-----------------------------------------------------------------------+
|  BETTERCONNECT DESKTOP APP (com.nuclide.betterconnect, GTK3 + Cairo)  |
|  3-Step Connect Bar | 4-Endpoint TLS RTT Probe | Live Preview + Mixer |
+----------------------------------+------------------------------------+
                                   | Dispatches Drive A: .COM commands
                                   v
+-----------------------------------------------------------------------+
|  Z80 CPU + CP/M 2.2 KERNEL (ISO C99: c_src/z80.c, c_src/cpm_bios.c)   |
|  Page 0 (0x0000 BIOS, 0x0005 BDOS, 0x005C FCB, 0x0080 DMA)            |
|  Drive A: DIR STATUS WINDOW LIVE STOP SHIELD MIXER YT AUDIT OVERLAY   |
+----------------------------------+------------------------------------+
                                   | AF_UNIX NDJSON (BIOS Ports 0x40..4A)
                                   v
+-----------------------------------------------------------------------+
|  CONTINUOUS-CLOCK MEDIA ENGINE (GStreamer 1.28.2 + PipeWire + I420)   |
|  Wayland Portal Window Picker | Decoupled HP HD Cam PiP | Audio Mixer |
|  Encode-Once: x264 CBR 1080p30 (2.00s IDR) + AAC-LC 48kHz 128kbps     |
+------------------+-----------------------------------+----------------+
                   |                                   |
                   v                                   v
+------------------------------------+ +--------------------------------+
| YOUTUBE HLS PUT DUAL (copy=0 + 1)  | | YOUTUBE RTMPS DUAL (Pri + Bak) |
| Pure-RAM 2s .ts + media.m3u8       | | Isolated appsrc -> rtmp2sink   |
| Retry + zero master playlist       | | Auto-replays FLV+SPS/PPS hdrs  |
+------------------------------------+ +--------------------------------+
```

## 3. One-Command Install & Launch

```bash
git clone https://github.com/Nicholas-Michael-Kloster/BetterConnect.git
cd BetterConnect
./install.sh
```

Launch **BetterConnect** from the Ubuntu App Launcher (or terminal):

```bash
betterconnect              # Open BetterConnect desktop app
betterconnect probe        # Measure live TLS RTT to all 4 YouTube ingest POPs
betterconnect key set      # Save YouTube Stream Key securely (mode 0600)
betterconnect doctor       # Full hardware, GStreamer, PipeWire, YouTube & privacy audit
betterconnect shell        # Interactive pure Z80 CP/M 2.2 A> broadcast shell
betterconnect exec STATUS  # Run a single Drive A: .COM binary against the live deck
```

*(Legacy alias `cpm-cast` remains installed and fully compatible.)*

## 4. Drive A: Assembled Z80 `.COM` Command Suite

| CP/M Command | Binary | BIOS Port Action |
| :--- | :--- | :--- |
| `DIR` | `A:DIR.COM` | List all assembled Drive `A:` `.COM` binaries |
| `STATUS` | `A:STATUS.COM` | Read BIOS hardware ports `0x41..0x47` and format live telemetry in Z80 machine code |
| `WINDOW` | `A:WINDOW.COM` | Open Wayland `xdg-desktop-portal` ScreenCast picker (`PersistMode=2` restore token) |
| `LIVE [RTMPS\|HLS\|DUAL]` | `A:LIVE.COM` | Lock GNOME DND and start Public YouTube Dual-Path broadcast |
| `STOP` | `A:STOP.COM` | Flush `#EXT-X-ENDLIST` / RTMPS EOS, stop broadcast, restore GNOME DND |
| `SHIELD [ON\|OFF\|TOGGLE]` | `A:SHIELD.COM` | Engage or release 1-frame Privacy Shield slate + automatic audio mute + camera LED off |
| `MIXER <mode>` | `A:MIXER.COM` | `MIC ON\|OFF`, `DESK ON\|OFF`, `CAM ON\|OFF`, `SILENT`, or `ALL` |
| `YT [FAILOVER]` | `A:YT.COM` | Show Primary/Backup ingest status & RTT, or trigger live failover re-anchor |
| `AUDIT` | `A:AUDIT.COM` | Run Mono Privacy Firewall & `0600` key-vault audit |
| `OVERLAY <text\|ON\|OFF>` | `A:OVERLAY.COM` | Update or toggle live `BetterConnect \| Nuclide Research \|\|\|` lower-third ticker |
| `HELP` | `A:HELP.COM` | Print Drive `A:` CP/M command reference via BDOS Function 9 |

## 5. Tests & Scope Limits

```bash
make test
```

- Intel VA-API hardware offload requires `intel-media-va-driver` on the host; when unavailable, BetterConnect uses multi-threaded `x264enc` (`superfast`, `zerolatency`, CBR), verified at a locked `30 fps` (`1920x1080`) on an 11th-Gen Intel Core i5-1145G7 across normal, webcam PiP, and Privacy Shield modes.
- YouTube requires one-time channel verification (and a 24-hour waiting period on brand-new channels) before accepting live streams.
- Open computational research tooling only (`advisory_only=True`, `clinical_action_authorized=False`, `cure_claim=False`, `wet_lab_validation_required=True`, `sentience_claimed=False`, `zoe_clone_claimed=False`, `l5_agi_qualified=False`).
