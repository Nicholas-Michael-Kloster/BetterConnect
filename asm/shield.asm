; A:SHIELD.COM - Instant 1-frame Privacy Shield (SHIELD ON | OFF | TOGGLE)
        ORG 0100H

BDOS       EQU 0005H
C_OUT      EQU 02H
FCB_TOK    EQU 005DH
FCB_TOK2   EQU 005EH
PORT_CMD   EQU 40H
PORT_RSP   EQU 48H
CMD_ON     EQU 06H
CMD_OFF    EQU 07H
CMD_TOG    EQU 08H

START:
        LD A, (FCB_TOK)
        CP 'O'
        JR NZ, DO_TOG
        LD A, (FCB_TOK2)
        CP 'N'
        JR Z, DO_ON
        CP 'F'
        JR Z, DO_OFF
DO_TOG:
        LD A, CMD_TOG
        JR SEND
DO_ON:
        LD A, CMD_ON
        JR SEND
DO_OFF:
        LD A, CMD_OFF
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
