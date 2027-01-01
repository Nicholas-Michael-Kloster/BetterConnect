; A:OVERLAY.COM - Update live Nuclide Research ||| CP/M status ticker on stream
        ORG 0100H

BDOS     EQU 0005H
C_OUT    EQU 02H
PORT_CMD EQU 40H
PORT_RSP EQU 48H
PORT_DMA EQU 4AH
CMD_OVL  EQU 14H

START:
        OUT (PORT_DMA), A
        LD A, CMD_OVL
        OUT (PORT_CMD), A
DRAIN:
        IN A, (PORT_RSP)
        OR A
        RET Z
        LD E, A
        LD C, C_OUT
        CALL BDOS
        JR DRAIN
