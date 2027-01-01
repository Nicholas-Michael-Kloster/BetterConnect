; A:PROBE.COM - Run 4-POP YouTube TLS preflight latency probe
        ORG 0100H

BDOS      EQU 0005H
C_OUT     EQU 02H
PORT_CMD  EQU 40H
PORT_RSP  EQU 48H
CMD_PROBE EQU 1CH

START:
        LD A, CMD_PROBE
        OUT (PORT_CMD), A
DRAIN:
        IN A, (PORT_RSP)
        OR A
        RET Z
        LD E, A
        LD C, C_OUT
        CALL BDOS
        JR DRAIN
