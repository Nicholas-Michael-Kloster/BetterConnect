; A:PIP.COM - Camera PiP corner and size layout (PIP [TL|TR|BL|BR] [S|M|L])
        ORG 0100H

BDOS        EQU 0005H
C_OUT       EQU 02H
C_STR       EQU 09H
FCB_TOK     EQU 005DH
PORT_CMD    EQU 40H
PORT_RSP    EQU 48H
PORT_DMA    EQU 4AH
PORT_PIP    EQU 4CH
CMD_SYNC    EQU 01H
CMD_PIP     EQU 1BH

START:
        OUT (PORT_DMA), A
        LD A, (FCB_TOK)
        CP ' '
        JR Z, SHOW_STATE
        CP '?'
        JR Z, SHOW_USAGE

        LD A, CMD_PIP
        OUT (PORT_CMD), A
DRAIN:
        IN A, (PORT_RSP)
        OR A
        RET Z
        LD E, A
        LD C, C_OUT
        CALL BDOS
        JR DRAIN

SHOW_STATE:
        LD A, CMD_SYNC
        OUT (PORT_CMD), A
        IN A, (PORT_PIP)
        LD B, A

        LD DE, MSG_HDR
        CALL PRSTR

        LD A, B
        AND 03H
        CP 0
        JR Z, C_TL
        CP 1
        JR Z, C_TR
        CP 2
        JR Z, C_BL
        LD DE, S_BR
        JR C_PR
C_TL:
        LD DE, S_TL
        JR C_PR
C_TR:
        LD DE, S_TR
        JR C_PR
C_BL:
        LD DE, S_BL
C_PR:
        CALL PRSTR

        LD E, ' '
        LD C, C_OUT
        PUSH BC
        CALL BDOS
        POP BC

        LD A, B
        SRL A
        SRL A
        AND 03H
        CP 0
        JR Z, Z_SM
        CP 1
        JR Z, Z_MD
        LD DE, S_LG
        JR Z_PR
Z_SM:
        LD DE, S_SM
        JR Z_PR
Z_MD:
        LD DE, S_MD
Z_PR:
        CALL PRSTR
        LD DE, MSG_TAIL
        CALL PRSTR
        RET

SHOW_USAGE:
        LD DE, MSG_USAGE
        CALL PRSTR
        RET

PRSTR:
        PUSH BC
        LD C, C_STR
        CALL BDOS
        POP BC
        RET

MSG_HDR:   DB "PIP: $"
S_TL:      DB "TL$"
S_TR:      DB "TR$"
S_BL:      DB "BL$"
S_BR:      DB "BR$"
S_SM:      DB "SM$"
S_MD:      DB "MD$"
S_LG:      DB "LG$"
MSG_TAIL:  DB 0DH, 0AH, "$"
MSG_USAGE: DB "USAGE: PIP [TL|TR|BL|BR] [S|M|L]", 0DH, 0AH, "$"
