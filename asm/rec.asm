; A:REC.COM - Local MPEG-TS recording control (REC [ON|OFF|STATUS])
        ORG 0100H

BDOS        EQU 0005H
C_OUT       EQU 02H
C_STR       EQU 09H
FCB_TOK     EQU 005DH
FCB_TOK2    EQU 005EH
PORT_CMD    EQU 40H
PORT_RSP    EQU 48H
PORT_DMA    EQU 4AH
CMD_REC_ON  EQU 18H
CMD_REC_OFF EQU 19H
CMD_REC_ST  EQU 1AH

START:
        OUT (PORT_DMA), A
        LD A, (FCB_TOK)
        CP ' '
        JR Z, DO_STATUS
        CP 'S'
        JR Z, DO_STATUS
        CP 'O'
        JR NZ, SHOW_USAGE
        LD A, (FCB_TOK2)
        CP 'N'
        JR Z, DO_ON
        CP 'F'
        JR Z, DO_OFF

SHOW_USAGE:
        LD DE, MSG_USAGE
        LD C, C_STR
        CALL BDOS
        RET

DO_ON:
        LD A, CMD_REC_ON
        JR SEND
DO_OFF:
        LD A, CMD_REC_OFF
        JR SEND
DO_STATUS:
        LD A, CMD_REC_ST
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

MSG_USAGE:
        DB "USAGE: REC [ON|OFF|STATUS]", 0DH, 0AH, "$"
