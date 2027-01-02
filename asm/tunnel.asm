; A:TUNNEL.COM - Managed cloudflared quick public share tunnel (TUNNEL [ON|OFF|STATUS])
        ORG 0100H

BDOS        EQU 0005H
C_OUT       EQU 02H
PORT_CMD    EQU 40H
PORT_RSP    EQU 48H
PORT_DMA    EQU 4AH
CMD_TUNNEL  EQU 20H

START:
        OUT (PORT_DMA), A
        LD A, CMD_TUNNEL
        OUT (PORT_CMD), A
DRAIN:
        IN A, (PORT_RSP)
        OR A
        RET Z
        LD E, A
        LD C, C_OUT
        CALL BDOS
        JR DRAIN
