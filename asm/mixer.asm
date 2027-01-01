; A:MIXER.COM - Control Mic, Desktop/Zoe Audio, HP HD Camera PiP, Silent & All modes
; Usage: MIXER MIC ON|OFF | MIXER DESK ON|OFF | MIXER CAM ON|OFF | MIXER SILENT | MIXER ALL
        ORG 0100H

BDOS        EQU 0005H
C_OUT       EQU 02H
C_STR       EQU 09H
DMA_LEN     EQU 0080H
DMA_BUF     EQU 0081H
FCB_TOK     EQU 005DH
PORT_CMD    EQU 40H
PORT_RSP    EQU 48H
PORT_DMA    EQU 4AH

CMD_MIC_ON  EQU 09H
CMD_MIC_OFF EQU 0AH
CMD_DSK_ON  EQU 0BH
CMD_DSK_OFF EQU 0CH
CMD_CAM_ON  EQU 0DH
CMD_CAM_OFF EQU 0EH
CMD_SILENT  EQU 0FH
CMD_ALL     EQU 10H

START:
        OUT (PORT_DMA), A
        LD A, (FCB_TOK)
        CP 'S'
        JR Z, DO_SILENT
        CP 'A'
        JR Z, DO_ALL
        CP 'M'
        JR Z, DO_MIC
        CP 'D'
        JR Z, DO_DESK
        CP 'C'
        JR Z, DO_CAM

        LD DE, MSG_USAGE
        LD C, C_STR
        CALL BDOS
        RET

DO_SILENT:
        LD A, CMD_SILENT
        JR SEND
DO_ALL:
        LD A, CMD_ALL
        JR SEND

DO_MIC:
        CALL CHECK_SECOND_OFF
        JR Z, M_OFF
        LD A, CMD_MIC_ON
        JR SEND
M_OFF:
        LD A, CMD_MIC_OFF
        JR SEND

DO_DESK:
        CALL CHECK_SECOND_OFF
        JR Z, D_OFF
        LD A, CMD_DSK_ON
        JR SEND
D_OFF:
        LD A, CMD_DSK_OFF
        JR SEND

DO_CAM:
        CALL CHECK_SECOND_OFF
        JR Z, C_OFF
        LD A, CMD_CAM_ON
        JR SEND
C_OFF:
        LD A, CMD_CAM_OFF
        JR SEND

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

; Scan CP/M command tail (0x0080) for second token starting with 'OF'/'of' (returns Z=1 if OFF)
CHECK_SECOND_OFF:
        LD A, (DMA_LEN)
        OR A
        JR Z, CSO_NOT_OFF
        LD B, A
        LD HL, DMA_BUF
; Skip leading spaces
CSO_SP1:
        LD A, (HL)
        CP ' '
        JR NZ, CSO_T1
        INC HL
        DJNZ CSO_SP1
        JR CSO_NOT_OFF
; Skip first token
CSO_T1:
        LD A, (HL)
        CP ' '
        JR Z, CSO_SP2
        INC HL
        DJNZ CSO_T1
        JR CSO_NOT_OFF
; Skip spaces between token 1 and token 2
CSO_SP2:
        LD A, (HL)
        CP ' '
        JR NZ, CSO_T2
        INC HL
        DJNZ CSO_SP2
        JR CSO_NOT_OFF
; Check if token 2 begins with O/o followed by F/f
CSO_T2:
        LD A, (HL)
        AND 5FH
        CP 'O'
        JR NZ, CSO_NOT_OFF
        DEC B
        JR Z, CSO_NOT_OFF
        INC HL
        LD A, (HL)
        AND 5FH
        CP 'F'
        RET
CSO_NOT_OFF:
        LD A, 1
        OR A
        RET

MSG_USAGE:
        DB "USAGE: MIXER MIC ON|OFF | DESK ON|OFF | CAM ON|OFF | SILENT | ALL", 0DH, 0AH, "$"
