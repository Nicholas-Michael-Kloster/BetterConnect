#ifndef CPMCAST_BIOS_H
#define CPMCAST_BIOS_H

#include "z80.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* Canonical CP/M 2.2 memory map */
#define CPM_WARM_BOOT_ADDR 0x0000u
#define CPM_BDOS_ENTRY     0x0005u
#define CPM_DEFAULT_FCB    0x005Cu
#define CPM_DEFAULT_DMA    0x0080u
#define CPM_TPA_START      0x0100u
#define CPM_BDOS_TRAP      0xF000u
#define CPM_BIOS_TRAP      0xFA00u

/* Broadcast BIOS I/O port map (0x40..0x4F) */
#define PORT_BC_CMD        0x40u
#define PORT_BC_STATUS     0x41u
#define PORT_BC_FPS        0x42u
#define PORT_BC_KBPS_LO    0x43u
#define PORT_BC_KBPS_HI    0x44u
#define PORT_BC_DROPPED    0x45u
#define PORT_BC_TRANSPORT  0x46u
#define PORT_BC_AUDIO_PEAK 0x47u
#define PORT_BC_RESP_BYTE  0x48u
#define PORT_BC_ARG_BYTE   0x49u
#define PORT_BC_LATCH_DMA  0x4Au
#define PORT_BC_EXT_STATUS 0x4Bu
#define PORT_BC_PIP_STATE  0x4Cu

/* Status register bitmasks (Port 0x41) */
#define BC_ST_LIVE         0x01u
#define BC_ST_SHIELD       0x02u
#define BC_ST_MIC          0x04u
#define BC_ST_DESK         0x08u
#define BC_ST_CAM          0x10u
#define BC_ST_PRIMARY_OK   0x20u
#define BC_ST_BACKUP_OK    0x40u
#define BC_ST_GUARD_TRIP   0x80u

/* Extended status register bitmasks (Port 0x4B) */
#define BC_EXT_RECORDING       0x01u
#define BC_EXT_DND_LOCKED      0x02u
#define BC_EXT_VAULT_READY     0x04u
#define BC_EXT_ENCODER_HW      0x08u
#define BC_EXT_SCREEN_ATTACHED 0x10u

/* PiP state register (Port 0x4C): bits0..1=corner (0=tl..3=br), bits2..3=size (0=sm..2=lg) */
#define BC_PIP_CORNER_MASK     0x03u
#define BC_PIP_SIZE_SHIFT      2u
#define BC_PIP_SIZE_MASK       0x0Cu
#define BC_PIP_DEFAULT_STATE   0x07u

/* Broadcast BIOS commands written to Port 0x40 */
enum bc_cmd_id {
    BC_CMD_SYNC           = 0x01,
    BC_CMD_LIVE_RTMPS     = 0x02,
    BC_CMD_LIVE_HLS       = 0x03,
    BC_CMD_LIVE_DUAL      = 0x04,
    BC_CMD_STOP           = 0x05,
    BC_CMD_SHIELD_ON      = 0x06,
    BC_CMD_SHIELD_OFF     = 0x07,
    BC_CMD_SHIELD_TOG     = 0x08,
    BC_CMD_MIC_ON         = 0x09,
    BC_CMD_MIC_OFF        = 0x0A,
    BC_CMD_DESK_ON        = 0x0B,
    BC_CMD_DESK_OFF       = 0x0C,
    BC_CMD_CAM_ON         = 0x0D,
    BC_CMD_CAM_OFF        = 0x0E,
    BC_CMD_SILENT         = 0x0F,
    BC_CMD_AUDIO_ALL      = 0x10,
    BC_CMD_PICK_WINDOW    = 0x11,
    BC_CMD_YT_FAILOVER    = 0x12,
    BC_CMD_AUDIT          = 0x13,
    BC_CMD_SET_OVERLAY    = 0x14,
    BC_CMD_DIR_LIST       = 0x15,
    BC_CMD_YT_STATUS      = 0x16,
    BC_CMD_DISPATCH_ARG   = 0x17,
    BC_CMD_REC_START      = 0x18,
    BC_CMD_REC_STOP       = 0x19,
    BC_CMD_REC_STATUS     = 0x1A,
    BC_CMD_PIP_LAYOUT     = 0x1B,
    BC_CMD_PROBE          = 0x1C,
    BC_CMD_RESTORE_WINDOW = 0x1D,
    BC_CMD_LIVE_UPLOAD    = 0x1E,
    BC_CMD_CLIP           = 0x1F,
    BC_CMD_TUNNEL         = 0x20
};

#define CPM_RESP_MAX 8192u
#define CPM_ARG_MAX  256u
#define CPM_OUT_MAX  16384u

typedef struct {
    char disk_a_dir[512];
    char ipc_socket_path[512];
    bool capture_stdout;
    bool warm_boot_requested;

    /* Broadcast telemetry shadow registers (Halbwachs pre(state) snapshot) */
    uint8_t status_bits;
    uint8_t ext_status_bits;
    uint8_t pip_state;
    uint8_t fps;
    uint16_t kbps;
    uint8_t dropped;
    uint8_t transport_mode; /* 0=OFFLINE, 1=RTMPS, 2=HLS, 3=DUAL, 4=UPLOAD */
    uint8_t audio_peak;
    bool ipc_connected;

    /* Response text buffer drained via IN A, (0x48) */
    char resp_buf[CPM_RESP_MAX];
    size_t resp_len;
    size_t resp_pos;

    /* Argument string buffer latched from DMA 0x0080 or OUT (0x49) */
    char arg_buf[CPM_ARG_MAX];
    size_t arg_len;

    /* Captured BDOS console output when capture_stdout is enabled */
    char out_buf[CPM_OUT_MAX];
    size_t out_len;
} cpm_env_t;

void cpm_env_init(cpm_env_t *env, const char *disk_a_dir, const char *ipc_socket_path);
void cpm_setup_memory(z80_cpu_t *cpu, cpm_env_t *env);
bool cpm_load_com(z80_cpu_t *cpu, cpm_env_t *env, const char *prog_name, const char *args);
int cpm_exec_command_line(z80_cpu_t *cpu, cpm_env_t *env, const char *cmdline, uint64_t max_steps);

#endif /* CPMCAST_BIOS_H */
