; A:STATUS.COM - Reads live Z80 BIOS hardware ports 0x41..0x4C & formats telemetry
        ORG 0100H

BDOS        EQU 0005H
C_OUT       EQU 02H
C_STR       EQU 09H
PORT_CMD    EQU 40H
PORT_STATUS EQU 41H
PORT_FPS    EQU 42H
PORT_KB_LO  EQU 43H
PORT_KB_HI  EQU 44H
PORT_DROP   EQU 45H
PORT_XPORT  EQU 46H
PORT_PEAK   EQU 47H
PORT_RSP    EQU 48H
PORT_EXT    EQU 4BH
PORT_PIP    EQU 4CH
CMD_SYNC    EQU 01H

START:
        LD A, CMD_SYNC
        OUT (PORT_CMD), A

        LD DE, HDR
        CALL PRSTR

        ; Latch status register into B
        IN A, (PORT_STATUS)
        LD B, A

        LD DE, L_STATE
        CALL PRSTR
        BIT 0, B
        JR Z, S_STDBY
        LD DE, S_LIVE
        JR S_P1
S_STDBY:
        LD DE, S_OFF
S_P1:
        CALL PRSTR

        LD DE, L_SHIELD
        CALL PRSTR
        BIT 1, B
        CALL PR_ONOFF

        LD DE, L_MIC
        CALL PRSTR
        BIT 2, B
        CALL PR_ONOFF

        LD DE, L_DESK
        CALL PRSTR
        BIT 3, B
        CALL PR_ONOFF

        LD DE, L_CAM
        CALL PRSTR
        BIT 4, B
        CALL PR_ONOFF

        LD DE, L_CRLF
        CALL PRSTR

        LD DE, L_PRI
        CALL PRSTR
        BIT 5, B
        CALL PR_OKNO

        LD DE, L_BAK
        CALL PRSTR
        BIT 6, B
        CALL PR_OKNO

        LD DE, L_GUARD
        CALL PRSTR
        BIT 7, B
        JR Z, G_CLR
        LD DE, S_TRIP
        JR G_P
G_CLR:
        LD DE, S_CLEAR
G_P:
        CALL PRSTR

        LD DE, L_CRLF
        CALL PRSTR

        ; FPS from port 0x42
        LD DE, L_FPS
        CALL PRSTR
        IN A, (PORT_FPS)
        LD L, A
        LD H, 0
        CALL PR_U16

        ; KBPS 16-bit from ports 0x43/0x44
        LD DE, L_KBPS
        CALL PRSTR
        IN A, (PORT_KB_LO)
        LD L, A
        IN A, (PORT_KB_HI)
        LD H, A
        CALL PR_U16

        ; Dropped frames from port 0x45
        LD DE, L_DROP
        CALL PRSTR
        IN A, (PORT_DROP)
        LD L, A
        LD H, 0
        CALL PR_U16

        ; Audio peak from port 0x47
        LD DE, L_PEAK
        CALL PRSTR
        IN A, (PORT_PEAK)
        LD L, A
        LD H, 0
        CALL PR_U16

        ; Transport mode from port 0x46
        LD DE, L_XPORT
        CALL PRSTR
        IN A, (PORT_XPORT)
        CP 1
        JR Z, T_RTMPS
        CP 2
        JR Z, T_HLS
        CP 3
        JR Z, T_DUAL
        CP 4
        JR Z, T_UPL
        LD DE, S_TNONE
        JR T_PR
T_RTMPS:
        LD DE, S_TRTMPS
        JR T_PR
T_HLS:
        LD DE, S_THLS
        JR T_PR
T_DUAL:
        LD DE, S_TDUAL
        JR T_PR
T_UPL:
        LD DE, S_TUPL
T_PR:
        CALL PRSTR
        LD DE, L_CRLF
        CALL PRSTR

        ; Extended Status Register (Port 0x4B)
        IN A, (PORT_EXT)
        LD B, A

        LD DE, L_REC
        CALL PRSTR
        BIT 0, B
        CALL PR_ONOFF

        LD DE, L_DND
        CALL PRSTR
        BIT 1, B
        CALL PR_ONOFF

        LD DE, L_VAULT
        CALL PRSTR
        BIT 2, B
        CALL PR_OKNO

        LD DE, L_ENC
        CALL PRSTR
        BIT 3, B
        JR Z, ENC_SW
        LD DE, S_HW
        JR ENC_PR
ENC_SW:
        LD DE, S_SW
ENC_PR:
        CALL PRSTR

        LD DE, L_SCR
        CALL PRSTR
        BIT 4, B
        CALL PR_ONOFF

        ; PiP State Register (Port 0x4C)
        IN A, (PORT_PIP)
        LD B, A
        LD DE, L_PIP
        CALL PRSTR

        LD A, B
        AND 03H
        CP 0
        JR Z, PC_TL
        CP 1
        JR Z, PC_TR
        CP 2
        JR Z, PC_BL
        LD DE, S_BR
        JR PC_PR
PC_TL:
        LD DE, S_TL
        JR PC_PR
PC_TR:
        LD DE, S_TR
        JR PC_PR
PC_BL:
        LD DE, S_BL
PC_PR:
        CALL PRSTR

        LD E, '/'
        LD C, C_OUT
        PUSH BC
        CALL BDOS
        POP BC

        LD A, B
        SRL A
        SRL A
        AND 03H
        CP 0
        JR Z, PS_SM
        CP 1
        JR Z, PS_MD
        LD DE, S_LG
        JR PS_PR
PS_SM:
        LD DE, S_SM
        JR PS_PR
PS_MD:
        LD DE, S_MD
PS_PR:
        CALL PRSTR

        LD DE, L_CRLF
        CALL PRSTR

        ; Drain any extended BIOS status line
DRAIN:
        IN A, (PORT_RSP)
        OR A
        RET Z
        LD E, A
        LD C, C_OUT
        CALL BDOS
        JR DRAIN

PRSTR:
        PUSH BC
        LD C, C_STR
        CALL BDOS
        POP BC
        RET

PR_ONOFF:
        JR Z, PO_OFF
        LD DE, S_ON
        JP PRSTR
PO_OFF:
        LD DE, S_OF
        JP PRSTR

PR_OKNO:
        JR Z, PN_NO
        LD DE, S_OK
        JP PRSTR
PN_NO:
        LD DE, S_DOWN
        JP PRSTR

; Print unsigned 16-bit integer in HL (pure Z80 decimal conversion)
PR_U16:
        PUSH BC
        PUSH DE
        LD C, 0
        LD DE, 10000
        CALL PR_DIG
        LD DE, 1000
        CALL PR_DIG
        LD DE, 100
        CALL PR_DIG
        LD DE, 10
        CALL PR_DIG
        LD A, L
        ADD A, '0'
        LD E, A
        LD C, C_OUT
        CALL BDOS
        POP DE
        POP BC
        RET

PR_DIG:
        LD B, 0
PD_LOOP:
        OR A
        SBC HL, DE
        JR C, PD_DONE
        INC B
        JR PD_LOOP
PD_DONE:
        ADD HL, DE
        LD A, B
        OR A
        JR NZ, PD_EMIT
        LD A, C
        OR A
        RET Z
PD_EMIT:
        LD C, 1
        LD A, B
        ADD A, '0'
        PUSH HL
        PUSH BC
        LD E, A
        LD C, C_OUT
        CALL BDOS
        POP BC
        POP HL
        RET

HDR:      DB "[CPM-CAST BIOS 0x41..0x4C TELEMETRY]", 0DH, 0AH, "$"
L_STATE:  DB "STREAM: $"
S_LIVE:   DB "LIVE  $"
S_OFF:    DB "IDLE  $"
L_SHIELD: DB "SHIELD: $"
L_MIC:    DB "MIC: $"
L_DESK:   DB "DESK: $"
L_CAM:    DB "CAM: $"
S_ON:     DB "ON  $"
S_OF:     DB "OFF $"
L_PRI:    DB "YT-PRIMARY: $"
L_BAK:    DB "YT-BACKUP: $"
S_OK:     DB "OK    $"
S_DOWN:   DB "--    $"
L_GUARD:  DB "MONO-GUARD: $"
S_CLEAR:  DB "CLEAR$"
S_TRIP:   DB "TRIPPED!$"
L_FPS:    DB "FPS: $"
L_KBPS:   DB "  KBPS: $"
L_DROP:   DB "  DROP: $"
L_PEAK:   DB "  PEAK%: $"
L_XPORT:  DB "  MODE: $"
S_TNONE:  DB "IDLE$"
S_TRTMPS: DB "RTMPS-DUAL$"
S_THLS:   DB "HLS-PUT-DUAL$"
S_TDUAL:  DB "HLS+RTMPS$"
S_TUPL:   DB "UPLOAD-LIVE$"
L_REC:    DB "REC: $"
L_DND:    DB "DND: $"
L_VAULT:  DB "VAULT: $"
L_ENC:    DB "ENC: $"
S_HW:     DB "HW  $"
S_SW:     DB "SW  $"
L_SCR:    DB "SCR: $"
L_PIP:    DB "PIP: $"
S_TL:     DB "TL$"
S_TR:     DB "TR$"
S_BL:     DB "BL$"
S_BR:     DB "BR$"
S_SM:     DB "SM$"
S_MD:     DB "MD$"
S_LG:     DB "LG$"
L_CRLF:   DB 0DH, 0AH, "$"
