; A:LIVE.COM - Start Public YouTube Live broadcast (HLS default, RTMPS, or DUAL)
        ORG 0100H

BDOS        EQU 0005H
C_OUT       EQU 02H
FCB_TOK     EQU 005DH
PORT_CMD    EQU 40H
PORT_RSP    EQU 48H
PORT_DMA    EQU 4AH
CMD_RTMPS   EQU 02H
CMD_HLS     EQU 03H
CMD_DUAL    EQU 04H

START:
        OUT (PORT_DMA), A
        ; Inspect first char of default CP/M FCB token at 0x005D (already uppercased by CCP)
        LD A, (FCB_TOK)
        CP 'R'
        JR Z, DO_RTMPS
        CP 'D'
        JR Z, DO_DUAL
        ; Default or 'H' -> YouTube HLS HTTPS PUT Active-Active Primary+Backup
        LD A, CMD_HLS
        JR SEND
DO_RTMPS:
        LD A, CMD_RTMPS
        JR SEND
DO_DUAL:
        LD A, CMD_DUAL
SEND:
        OUT (PORT_CMD), A
DRAIN:
        IN A, (PORT_RSP)
        OR A
        RET Z
        LD E, A
        LD C, C_OUT
        CALL BDOS
        JR DRAIN
