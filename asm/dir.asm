; A:DIR.COM - List Drive A: .COM binaries via Broadcast BIOS port 0x40/0x48
        ORG 0100H

BDOS    EQU 0005H
C_OUT   EQU 02H
PORT_CMD EQU 40H
PORT_RSP EQU 48H
CMD_DIR  EQU 15H

START:
        LD A, CMD_DIR
        OUT (PORT_CMD), A
DRAIN:
        IN A, (PORT_RSP)
        OR A
        RET Z
        LD E, A
        LD C, C_OUT
        CALL BDOS
        JR DRAIN
