; A:AUDIT.COM - Mono Privacy Firewall & Key Vault 0600 Live Audit
        ORG 0100H

BDOS      EQU 0005H
C_OUT     EQU 02H
PORT_CMD  EQU 40H
PORT_RSP  EQU 48H
CMD_AUDIT EQU 13H

START:
        LD A, CMD_AUDIT
        OUT (PORT_CMD), A
DRAIN:
        IN A, (PORT_RSP)
        OR A
        RET Z
        LD E, A
        LD C, C_OUT
        CALL BDOS
        JR DRAIN
