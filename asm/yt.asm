; A:YT.COM - YouTube Primary+Backup transport telemetry or manual FAILOVER
        ORG 0100H

BDOS       EQU 0005H
C_OUT      EQU 02H
FCB_TOK    EQU 005DH
PORT_CMD   EQU 40H
PORT_RSP   EQU 48H
CMD_FAIL   EQU 12H
CMD_YTSTAT EQU 16H

START:
        LD A, (FCB_TOK)
        CP 'F'
        JR Z, DO_FAILOVER
        LD A, CMD_YTSTAT
        JR SEND
DO_FAILOVER:
        LD A, CMD_FAIL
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
