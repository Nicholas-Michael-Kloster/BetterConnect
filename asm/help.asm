; A:HELP.COM - CPM-CAST 2.2 Broadcast OS Command Reference
        ORG 0100H

BDOS    EQU 0005H
C_STR   EQU 09H

START:
        LD DE, MSG_HELP
        LD C, C_STR
        CALL BDOS
        RET

MSG_HELP:
        DB "CPM-CAST 2.2 BROADCAST OS  [Nuclide Research |||]", 0DH, 0AH
        DB "--------------------------------------------------------", 0DH, 0AH
        DB "DIR                 List Drive A: Z80 .COM utilities", 0DH, 0AH
        DB "STATUS              Read BIOS ports 0x41..0x4C telemetry", 0DH, 0AH
        DB "WINDOW              Open Wayland ScreenCast Window Picker", 0DH, 0AH
        DB "LIVE [UPLOAD|HLS|RTMPS|DUAL] Start Upload or YouTube Live", 0DH, 0AH
        DB "STOP                Stop live stream & restore DND", 0DH, 0AH
        DB "CLIP [title]        Clip last 30s GOP ring to Upload VOD", 0DH, 0AH
        DB "TUNNEL [ON|OFF|ST]  Public cloudflared share link & QR", 0DH, 0AH
        DB "REC [ON|OFF|STATUS] Local MPEG-TS broadcast recording", 0DH, 0AH
        DB "PIP [TL|TR|BL|BR] [S|M|L] Set camera PiP corner and size", 0DH, 0AH
        DB "PROBE               Run 4-POP YouTube TLS RTT preflight", 0DH, 0AH
        DB "SHIELD [ON|OFF|TOG] Instant 1-frame Privacy Shield slate", 0DH, 0AH
        DB "MIXER <arg>         MIC/DESK/CAM ON|OFF | SILENT | ALL", 0DH, 0AH
        DB "YT [FAILOVER]       YouTube Primary+Backup ingest health", 0DH, 0AH
        DB "AUDIT               Mono Privacy Firewall & key audit", 0DH, 0AH
        DB "OVERLAY <text>      Update live broadcast status ticker", 0DH, 0AH
        DB "EXIT                Leave CP/M console", 0DH, 0AH, "$"
