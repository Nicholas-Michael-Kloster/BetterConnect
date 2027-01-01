; A:WINDOW.COM - Trigger Wayland xdg-desktop-portal ScreenCast Window/Monitor picker
        ORG 0100H

BDOS     EQU 0005H
C_OUT    EQU 02H
PORT_CMD EQU 40H
PORT_RSP EQU 48H
CMD_PICK EQU 11H

START:
        LD A, CMD_PICK
        OUT (PORT_CMD), A
DRAIN:
        IN A, (PORT_RSP)
        OR A
        RET Z
        LD E, A
        LD C, C_OUT
        CALL BDOS
        JR DRAIN
