; A:STOP.COM - Gracefully stop YouTube stream and restore GNOME Do Not Disturb
        ORG 0100H

BDOS     EQU 0005H
C_OUT    EQU 02H
PORT_CMD EQU 40H
PORT_RSP EQU 48H
CMD_STOP EQU 05H

START:
        LD A, CMD_STOP
        OUT (PORT_CMD), A
DRAIN:
        IN A, (PORT_RSP)
        OR A
        RET Z
        LD E, A
        LD C, C_OUT
        CALL BDOS
        JR DRAIN
