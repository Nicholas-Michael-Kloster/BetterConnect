# CPM-CAST: CP/M-80 Broadcast Operating System for YouTube Live

**Nuclide Research |||**

`CPM-CAST` replaces monolithic studio broadcasters with a deterministic 64K Z80 CP/M 2.2 control kernel driving a continuous-clock Wayland/PipeWire video compositor and dual-path YouTube Live transport. Every control command executes as genuine assembled Z80 machine code loaded at `0x0100` on virtual Drive `A:`, issuing hardware-style BIOS port writes (`0x40..0x4A`) over a bounded `AF_UNIX` bridge to the native media engine.

## 1. Problem and Invariants

Standard single-socket desktop broadcasters fail live engineering streams in three concrete ways:
1. A transient Wi-Fi or ISP drop breaks the lone RTMP TCP socket and interrupts the capture/encoder clock.
2. Switching scenes, toggling audio inputs, or detaching a captured window risks PTS/DTS discontinuities.
3. No built-in runtime privacy firewall watches for password managers, private archives, or `.env` files appearing while live.

`CPM-CAST` enforces four architectural invariants:
- **Bounded Synchronous Control Plane:** The ISO C99 Z80 CPU executes each CP/M `.COM` command under a hard step watchdog (`max_steps`), preventing unbounded loops or network stalls from freezing broadcast controls.
- **Continuous Master Clock:** Both video (`compositor`) and audio (`audiomixer`) anchor to always-live synthetic clock sources (obsidian canvas + 48 kHz stereo silence floor), so window re-picks, camera PiP toggles, silent mode, and 1-frame Privacy Shield transitions emit uninterrupted CBR H.264 (2.00s closed GOP) and AAC-LC frames.
- **Active-Active Dual YouTube Ingest:** One encoder pass feeds simultaneous Primary and Backup YouTube endpoints over either isolated auto-reconnecting **RTMPS** (`a.rtmps.youtube.com` + `b.rtmps.youtube.com?backup=1`) or pure-RAM IDR-aligned **HLS HTTPS PUT** (`a.upload.youtube.com copy=0` + `b.upload.youtube.com copy=1`, rolling 5-segment media playlist, zero master playlist, zero disk segment thrashing).
- **Mono Privacy Shield Firewall:** Wayland `xdg-desktop-portal` ScreenCast isolates selected windows from uncaptured desktop apps; GNOME Do Not Disturb locks automatically while live; a `0600` local key vault keeps YouTube Stream Keys out of `/proc/<pid>/cmdline`; and a 1-frame (`F12` / `SHIELD ON`) full-canvas slate plus automatic audio mute engages immediately on command or sensitive-process detection.

## 2. Architecture

```text
+-----------------------------------------------------------------------+
|  LAYER 1: Z80 CPU + CP/M 2.2 KERNEL (ISO C99: c_src/z80.c, cpm_bios.c)|
|  Page 0 (0x0000 BIOS, 0x0005 BDOS, 0x005C FCB, 0x0080 DMA)            |
|  Drive A: DIR STATUS WINDOW LIVE STOP SHIELD MIXER YT AUDIT OVERLAY   |
+----------------------------------+------------------------------------+
                                   | AF_UNIX NDJSON (BIOS Ports 0x40..4A)
                                   v
+-----------------------------------------------------------------------+
|  LAYER 2: CONTINUOUS-CLOCK MEDIA ENGINE (GStreamer 1.28.2 + PipeWire) |
|  Wayland Portal ScreenCast + HP HD Cam PiP + Mic/Desktop/Silent Mixer |
|  Cairo 1-Frame Shield & Lower-Third -> x264 CBR (2s IDR) + AAC 128k   |
+------------------+-----------------------------------+----------------+
                   |                                   |
                   v                                   v
+------------------------------------+ +--------------------------------+
| LAYER 3A: YOUTUBE HLS PUT ENGINE   | | LAYER 3B: YOUTUBE RTMPS DUAL   |
| Pure-RAM 2s .ts + media.m3u8       | | Isolated appsrc -> rtmp2sink   |
| copy=0 (Primary) + copy=1 (Backup) | | Primary + Backup auto-recover  |
+------------------------------------+ +--------------------------------+
```

## 3. Build and Quick Start

```bash
cd /home/cowboy/research/cpm-cast
make all
make test
```

Check local hardware, PipeWire devices, GStreamer plugins, and Mono privacy audit:

```bash
cpm-cast doctor
```

Store your YouTube Stream Key securely (`chmod 0600` in `~/.config/cpm-cast/youtube.key`, never passed on argv):

```bash
cpm-cast key set
cpm-cast key status
```

Launch the native GTK3 GEM Broadcast Deck (live video preview, 4-mode audio/camera mixer, `F12` Privacy Shield, and docked `A>` CP/M console):

```bash
cpm-cast deck
```

Or drive the broadcast from any terminal via the genuine Z80 CP/M 2.2 `A>` shell or single-shot commands:

```bash
cpm-cast shell
cpm-cast exec "STATUS"
cpm-cast exec "SHIELD ON"
cpm-cast exec "MIXER ALL"
cpm-cast exec "LIVE RTMPS"
```

## 4. Drive A: Assembled Z80 `.COM` Command Suite

| CP/M Command | Binary | BIOS Port Action |
| :--- | :--- | :--- |
| `DIR` | `A:DIR.COM` | List all assembled Drive `A:` `.COM` binaries |
| `STATUS` | `A:STATUS.COM` | Read BIOS hardware ports `0x41..0x47` and format live telemetry in Z80 machine code |
| `WINDOW` | `A:WINDOW.COM` | Open Wayland `xdg-desktop-portal` ScreenCast picker (`PersistMode=2` restore token) |
| `LIVE [RTMPS\|HLS\|DUAL]` | `A:LIVE.COM` | Lock GNOME DND and start Public YouTube Dual-Path broadcast |
| `STOP` | `A:STOP.COM` | Flush `#EXT-X-ENDLIST` / RTMPS EOS, stop broadcast, restore GNOME DND |
| `SHIELD [ON\|OFF\|TOGGLE]` | `A:SHIELD.COM` | Engage or release 1-frame Privacy Shield slate + automatic audio mute |
| `MIXER <mode>` | `A:MIXER.COM` | `MIC ON\|OFF`, `DESK ON\|OFF`, `CAM ON\|OFF`, `SILENT`, or `ALL` |
| `YT [FAILOVER]` | `A:YT.COM` | Show Primary/Backup ingest status & RTT, or trigger live failover re-anchor |
| `AUDIT` | `A:AUDIT.COM` | Run Mono Privacy Firewall & `0600` key-vault audit |
| `OVERLAY <text\|ON\|OFF>` | `A:OVERLAY.COM` | Update or toggle live `Nuclide Research \|\|\|` lower-third ticker |
| `HELP` | `A:HELP.COM` | Print Drive `A:` CP/M command reference via BDOS Function 9 |

## 5. YouTube Protocol Selection

- **RTMPS Dual (`LIVE RTMPS`):** Works immediately with any standard YouTube Studio Stream Key. Streams simultaneously to `rtmps://a.rtmps.youtube.com/live2/<key>` and `rtmps://b.rtmps.youtube.com/live2?backup=1/<key>` through isolated reconnecting pipelines.
- **HLS HTTPS PUT Dual (`LIVE HLS`):** For YouTube Studio Stream Keys created with protocol **HLS**. Pushes pure-RAM 2-second MPEG-TS segments and rolling 5-segment `media.m3u8` playlists over persistent HTTPS PUT keep-alive to `a.upload.youtube.com` (`copy=0`) and `b.upload.youtube.com` (`copy=1`).
- **DUAL (`LIVE DUAL`):** Runs both HLS and RTMPS simultaneously when separate `youtube_rtmps.key` and `youtube_hls.key` keys are saved via `cpm-cast key set --kind rtmps` and `cpm-cast key set --kind hls`.

## 6. Known Scope Limits

- Intel VA-API hardware encoding requires `intel-media-va-driver` (not installed on this host); `CPM-CAST` uses `x264enc` (`veryfast`, `zerolatency`, CBR), verified at >2x real-time for 1080p30 on an 11th-Gen Intel Core i5-1145G7.
- YouTube requires one-time channel verification (and a 24-hour waiting period on brand-new channels) before accepting live streams.
- Open computational research tooling only (`advisory_only=True`, `clinical_action_authorized=False`, `cure_claim=False`, `wet_lab_validation_required=True`, `sentience_claimed=False`, `zoe_clone_claimed=False`, `l5_agi_qualified=False`).
