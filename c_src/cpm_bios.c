#define _POSIX_C_SOURCE 200809L

#include "cpm_bios.h"

#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

static void console_emit_char(cpm_env_t *env, char ch) {
    if (env->capture_stdout) {
        if (env->out_len + 1u < CPM_OUT_MAX) {
            env->out_buf[env->out_len++] = ch;
            env->out_buf[env->out_len] = '\0';
        }
    } else {
        putchar((unsigned char)ch);
        fflush(stdout);
    }
}

static void set_resp(cpm_env_t *env, const char *text) {
    size_t n = strlen(text);
    if (n >= CPM_RESP_MAX) n = CPM_RESP_MAX - 1u;
    memcpy(env->resp_buf, text, n);
    env->resp_buf[n] = '\0';
    env->resp_len = n;
    env->resp_pos = 0;
}

static void json_escape(const char *src, char *dst, size_t cap) {
    size_t j = 0;
    for (size_t i = 0; src[i] != '\0' && j + 2u < cap; i++) {
        unsigned char c = (unsigned char)src[i];
        if (c == '"' || c == '\\') {
            if (j + 2u >= cap) break;
            dst[j++] = '\\';
            dst[j++] = (char)c;
        } else if (c >= 0x20u && c < 0x7Fu) {
            dst[j++] = (char)c;
        } else if (c == '\t') {
            dst[j++] = ' ';
        }
    }
    dst[j] = '\0';
}

/* Key-aware JSON scanner skipping string literal values and nested objects */
static const char *json_skip_ws(const char *p) {
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') {
        p++;
    }
    return p;
}

static const char *json_find_key(const char *json, const char *key) {
    if (!json || !key) return NULL;
    size_t key_len = strlen(key);
    int depth = 0;
    const char *p = json;

    while (*p != '\0') {
        char c = *p;
        if (c == '{' || c == '[') {
            depth++;
            p++;
            continue;
        }
        if (c == '}' || c == ']') {
            if (depth > 0) depth--;
            p++;
            continue;
        }
        if (c == '"') {
            p++;
            const char *str_start = p;
            bool has_escape = false;
            while (*p != '\0' && *p != '"') {
                if (*p == '\\' && p[1] != '\0') {
                    has_escape = true;
                    p += 2;
                } else {
                    p++;
                }
            }
            const char *str_end = p;
            if (*p == '"') {
                p++;
            } else {
                break;
            }
            const char *after = json_skip_ws(p);
            if (*after == ':' && depth == 1 && !has_escape) {
                size_t tok_len = (size_t)(str_end - str_start);
                if (tok_len == key_len && memcmp(str_start, key, key_len) == 0) {
                    return json_skip_ws(after + 1);
                }
            }
            p = after;
            continue;
        }
        p++;
    }
    return NULL;
}

static bool json_get_bool(const char *json, const char *key, bool *out) {
    const char *p = json_find_key(json, key);
    if (!p) return false;
    if (strncmp(p, "true", 4) == 0 && !isalnum((unsigned char)p[4]) && p[4] != '_') {
        *out = true;
        return true;
    }
    if (strncmp(p, "false", 5) == 0 && !isalnum((unsigned char)p[5]) && p[5] != '_') {
        *out = false;
        return true;
    }
    char *end = NULL;
    long v = strtol(p, &end, 10);
    if (end != p) {
        *out = (v != 0);
        return true;
    }
    return false;
}

static bool json_get_int(const char *json, const char *key, long *out) {
    const char *p = json_find_key(json, key);
    if (!p) return false;
    if (strncmp(p, "true", 4) == 0 && !isalnum((unsigned char)p[4]) && p[4] != '_') {
        *out = 1;
        return true;
    }
    if (strncmp(p, "false", 5) == 0 && !isalnum((unsigned char)p[5]) && p[5] != '_') {
        *out = 0;
        return true;
    }
    char *end = NULL;
    long v = strtol(p, &end, 10);
    if (end == p) return false;
    *out = v;
    return true;
}

static bool json_get_string(const char *json, const char *key, char *out, size_t cap) {
    const char *p = json_find_key(json, key);
    if (!p || *p != '"' || cap == 0u) return false;
    p++;
    size_t j = 0;
    while (*p != '\0' && *p != '"') {
        char ch;
        if (*p == '\\' && p[1] != '\0') {
            p++;
            if (*p == 'n') ch = '\n';
            else if (*p == 'r') ch = '\r';
            else if (*p == 't') ch = '\t';
            else if (*p == 'u' &&
                     isxdigit((unsigned char)p[1]) &&
                     isxdigit((unsigned char)p[2]) &&
                     isxdigit((unsigned char)p[3]) &&
                     isxdigit((unsigned char)p[4])) {
                char hex[5];
                unsigned long cp;
                hex[0] = p[1];
                hex[1] = p[2];
                hex[2] = p[3];
                hex[3] = p[4];
                hex[4] = '\0';
                cp = strtoul(hex, NULL, 16);
                p += 4;
                if (cp == 0x00B7u) ch = '|';
                else if (cp >= 0x20u && cp <= 0x7Eu) ch = (char)cp;
                else ch = '?';
            }
            else ch = *p;
        } else {
            ch = *p;
        }
        if (j + 1u < cap) {
            out[j++] = ch;
        }
        p++;
    }
    out[j] = '\0';
    return true;
}

static void apply_telemetry_from_json(cpm_env_t *env, const char *json) {
    bool b = false;
    long v = 0;
    uint8_t bits = 0u;
    if (json_get_bool(json, "live", &b) && b) bits |= BC_ST_LIVE;
    if (json_get_bool(json, "shield", &b) && b) bits |= BC_ST_SHIELD;
    if (json_get_bool(json, "mic", &b) && b) bits |= BC_ST_MIC;
    if (json_get_bool(json, "desktop", &b) && b) bits |= BC_ST_DESK;
    if (json_get_bool(json, "camera", &b) && b) bits |= BC_ST_CAM;
    if (json_get_bool(json, "primary_ok", &b) && b) bits |= BC_ST_PRIMARY_OK;
    if (json_get_bool(json, "backup_ok", &b) && b) bits |= BC_ST_BACKUP_OK;
    if (json_get_bool(json, "guard_tripped", &b) && b) bits |= BC_ST_GUARD_TRIP;
    env->status_bits = bits;

    uint8_t ext = 0u;
    if (json_get_bool(json, "recording", &b) && b) ext |= BC_EXT_RECORDING;
    if (json_get_bool(json, "dnd_locked", &b) && b) ext |= BC_EXT_DND_LOCKED;
    if (json_get_bool(json, "vault_ready", &b) && b) ext |= BC_EXT_VAULT_READY;
    if (json_get_bool(json, "encoder_hw", &b) && b) ext |= BC_EXT_ENCODER_HW;
    if (json_get_bool(json, "screen_attached", &b) && b) ext |= BC_EXT_SCREEN_ATTACHED;
    env->ext_status_bits = ext;

    char sval[32];
    uint8_t corner = env->pip_state & BC_PIP_CORNER_MASK;
    uint8_t size_bits = (uint8_t)((env->pip_state & BC_PIP_SIZE_MASK) >> BC_PIP_SIZE_SHIFT);
    if (json_get_string(json, "pip_corner", sval, sizeof(sval))) {
        if (strcasecmp(sval, "tl") == 0) corner = 0u;
        else if (strcasecmp(sval, "tr") == 0) corner = 1u;
        else if (strcasecmp(sval, "bl") == 0) corner = 2u;
        else if (strcasecmp(sval, "br") == 0) corner = 3u;
    }
    if (json_get_string(json, "pip_size", sval, sizeof(sval))) {
        if (strcasecmp(sval, "sm") == 0 || strcasecmp(sval, "s") == 0) size_bits = 0u;
        else if (strcasecmp(sval, "md") == 0 || strcasecmp(sval, "m") == 0) size_bits = 1u;
        else if (strcasecmp(sval, "lg") == 0 || strcasecmp(sval, "l") == 0) size_bits = 2u;
    }
    env->pip_state = (uint8_t)((corner & 0x03u) | ((size_bits & 0x03u) << BC_PIP_SIZE_SHIFT));

    if (json_get_int(json, "fps", &v)) {
        if (v < 0) v = 0;
        if (v > 255) v = 255;
        env->fps = (uint8_t)v;
    }
    if (json_get_int(json, "kbps", &v)) {
        if (v < 0) v = 0;
        if (v > 65535) v = 65535;
        env->kbps = (uint16_t)v;
    }
    if (json_get_int(json, "dropped", &v)) {
        if (v < 0) v = 0;
        if (v > 255) v = 255;
        env->dropped = (uint8_t)v;
    }
    if (json_get_int(json, "transport_code", &v)) {
        if (v < 0) v = 0;
        if (v > 4) v = 4;
        env->transport_mode = (uint8_t)v;
    }
    if (json_get_int(json, "audio_peak", &v)) {
        if (v < 0) v = 0;
        if (v > 100) v = 100;
        env->audio_peak = (uint8_t)v;
    }

    char msg[CPM_RESP_MAX];
    if (json_get_string(json, "message", msg, sizeof(msg))) {
        set_resp(env, msg);
    }
}

static bool bios_ipc_call(cpm_env_t *env, const char *cmd_name, const char *arg) {
    if (env->ipc_socket_path[0] == '\0') {
        env->ipc_connected = false;
        return false;
    }

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        env->ipc_connected = false;
        return false;
    }

    struct timeval tv;
    tv.tv_sec = 6;
    tv.tv_usec = 0;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    snprintf(addr.sun_path, sizeof(addr.sun_path), "%.107s", env->ipc_socket_path);

    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        close(fd);
        env->ipc_connected = false;
        return false;
    }

    char esc_arg[512];
    json_escape(arg ? arg : "", esc_arg, sizeof(esc_arg));
    char req[768];
    int n = snprintf(req, sizeof(req), "{\"cmd\":\"%s\",\"arg\":\"%s\"}\n", cmd_name, esc_arg);
    if (n <= 0 || write(fd, req, (size_t)n) < 0) {
        close(fd);
        env->ipc_connected = false;
        return false;
    }

    char resp[CPM_RESP_MAX];
    size_t total = 0;
    while (total + 1u < sizeof(resp)) {
        ssize_t r = read(fd, resp + total, sizeof(resp) - 1u - total);
        if (r <= 0) break;
        total += (size_t)r;
        if (memchr(resp, '\n', total) != NULL) break;
    }
    resp[total] = '\0';
    close(fd);

    if (total == 0u) {
        env->ipc_connected = false;
        return false;
    }

    env->ipc_connected = true;
    apply_telemetry_from_json(env, resp);
    return true;
}

static bool parse_pip_layout_arg(cpm_env_t *env, const char *arg) {
    uint8_t corner = env->pip_state & BC_PIP_CORNER_MASK;
    uint8_t size_bits = (uint8_t)((env->pip_state & BC_PIP_SIZE_MASK) >> BC_PIP_SIZE_SHIFT);
    bool matched_any = false;
    if (!arg) return false;
    const char *p = arg;
    while (*p != '\0') {
        while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n' || *p == ',') p++;
        if (*p == '\0') break;
        char tok[16];
        size_t ti = 0;
        while (*p != '\0' && *p != ' ' && *p != '\t' && *p != '\r' && *p != '\n' && *p != ',') {
            if (ti + 1u < sizeof(tok)) {
                tok[ti++] = (char)toupper((unsigned char)*p);
            }
            p++;
        }
        tok[ti] = '\0';
        if (strcmp(tok, "TL") == 0) { corner = 0u; matched_any = true; }
        else if (strcmp(tok, "TR") == 0) { corner = 1u; matched_any = true; }
        else if (strcmp(tok, "BL") == 0) { corner = 2u; matched_any = true; }
        else if (strcmp(tok, "BR") == 0) { corner = 3u; matched_any = true; }
        else if (strcmp(tok, "S") == 0 || strcmp(tok, "SM") == 0 || strcmp(tok, "SMALL") == 0) { size_bits = 0u; matched_any = true; }
        else if (strcmp(tok, "M") == 0 || strcmp(tok, "MD") == 0 || strcmp(tok, "MEDIUM") == 0) { size_bits = 1u; matched_any = true; }
        else if (strcmp(tok, "L") == 0 || strcmp(tok, "LG") == 0 || strcmp(tok, "LARGE") == 0) { size_bits = 2u; matched_any = true; }
        else { return false; }
    }
    if (!matched_any) return false;
    env->pip_state = (uint8_t)((corner & 0x03u) | ((size_bits & 0x03u) << BC_PIP_SIZE_SHIFT));
    return true;
}

static const char *pip_corner_str(uint8_t pip_state) {
    static const char *const corners[4] = {"TL", "TR", "BL", "BR"};
    return corners[pip_state & BC_PIP_CORNER_MASK];
}

static const char *pip_size_str(uint8_t pip_state) {
    uint8_t sz = (uint8_t)((pip_state & BC_PIP_SIZE_MASK) >> BC_PIP_SIZE_SHIFT);
    if (sz == 0u) return "SM";
    if (sz == 1u) return "MD";
    return "LG";
}

static void handle_local_fallback(cpm_env_t *env, uint8_t cmd_id, const char *cmd_name) {
    /* Deterministic offline/standalone CP/M state machine fallback when Media Engine daemon is not attached */
    switch (cmd_id) {
        case BC_CMD_SYNC:
            set_resp(env, "BIOS: OFFLINE MODE (MEDIA ENGINE NOT ATTACHED - START WITH 'cpm-cast deck' OR 'cpm-cast daemon')\r\n");
            break;
        case BC_CMD_LIVE_RTMPS:
            env->status_bits |= (BC_ST_LIVE | BC_ST_PRIMARY_OK | BC_ST_BACKUP_OK);
            env->transport_mode = 1;
            env->fps = 30;
            env->kbps = 6000;
            set_resp(env, "BIOS[SIM]: LIVE ARMED -> RTMPS PRIMARY+BACKUP (ATTACH MEDIA ENGINE FOR REAL INGEST)\r\n");
            break;
        case BC_CMD_LIVE_HLS:
            env->status_bits |= (BC_ST_LIVE | BC_ST_PRIMARY_OK | BC_ST_BACKUP_OK);
            env->transport_mode = 2;
            env->fps = 30;
            env->kbps = 6000;
            set_resp(env, "BIOS[SIM]: LIVE ARMED -> YOUTUBE HLS PUT COPY=0+COPY=1\r\n");
            break;
        case BC_CMD_LIVE_DUAL:
            env->status_bits |= (BC_ST_LIVE | BC_ST_PRIMARY_OK | BC_ST_BACKUP_OK);
            env->transport_mode = 3;
            env->fps = 30;
            env->kbps = 6000;
            set_resp(env, "BIOS[SIM]: LIVE ARMED -> DUAL HLS+RTMPS ACTIVE-ACTIVE\r\n");
            break;
        case BC_CMD_LIVE_UPLOAD:
            env->status_bits |= (BC_ST_LIVE | BC_ST_PRIMARY_OK);
            env->status_bits &= (uint8_t)~BC_ST_BACKUP_OK;
            env->transport_mode = 4;
            env->fps = 30;
            env->kbps = 6000;
            set_resp(env, "BIOS[SIM]: LIVE ARMED -> UPLOAD ACCOUNT LIVE INGEST\r\n");
            break;
        case BC_CMD_STOP:
            env->status_bits &= (uint8_t)~(BC_ST_LIVE | BC_ST_PRIMARY_OK | BC_ST_BACKUP_OK);
            env->transport_mode = 0;
            env->fps = 0;
            env->kbps = 0;
            set_resp(env, "BIOS[SIM]: BROADCAST STOPPED, GNOME DND RESTORED\r\n");
            break;
        case BC_CMD_SHIELD_ON:
            env->status_bits |= BC_ST_SHIELD;
            set_resp(env, "BIOS: PRIVACY SHIELD ENGAGED (1-FRAME SLATE ACTIVE)\r\n");
            break;
        case BC_CMD_SHIELD_OFF:
            env->status_bits &= (uint8_t)~BC_ST_SHIELD;
            set_resp(env, "BIOS: PRIVACY SHIELD DISENGAGED (LIVE CANVAS ACTIVE)\r\n");
            break;
        case BC_CMD_SHIELD_TOG:
            env->status_bits ^= BC_ST_SHIELD;
            set_resp(env, (env->status_bits & BC_ST_SHIELD)
                              ? "BIOS: PRIVACY SHIELD ENGAGED\r\n"
                              : "BIOS: PRIVACY SHIELD DISENGAGED\r\n");
            break;
        case BC_CMD_MIC_ON:
            env->status_bits |= BC_ST_MIC;
            set_resp(env, "BIOS: MICROPHONE UNMUTED\r\n");
            break;
        case BC_CMD_MIC_OFF:
            env->status_bits &= (uint8_t)~BC_ST_MIC;
            set_resp(env, "BIOS: MICROPHONE MUTED\r\n");
            break;
        case BC_CMD_DESK_ON:
            env->status_bits |= BC_ST_DESK;
            set_resp(env, "BIOS: DESKTOP/ZOE AUDIO MONITOR ON\r\n");
            break;
        case BC_CMD_DESK_OFF:
            env->status_bits &= (uint8_t)~BC_ST_DESK;
            set_resp(env, "BIOS: DESKTOP/ZOE AUDIO MONITOR OFF\r\n");
            break;
        case BC_CMD_CAM_ON:
            env->status_bits |= BC_ST_CAM;
            set_resp(env, "BIOS: HP HD CAMERA PIP ON\r\n");
            break;
        case BC_CMD_CAM_OFF:
            env->status_bits &= (uint8_t)~BC_ST_CAM;
            set_resp(env, "BIOS: HP HD CAMERA PIP OFF\r\n");
            break;
        case BC_CMD_SILENT:
            env->status_bits &= (uint8_t)~(BC_ST_MIC | BC_ST_DESK | BC_ST_CAM);
            set_resp(env, "BIOS: SILENT MODE ENGAGED (MIC=OFF DESK=OFF CAM=OFF)\r\n");
            break;
        case BC_CMD_AUDIO_ALL:
            env->status_bits |= (BC_ST_MIC | BC_ST_DESK | BC_ST_CAM);
            set_resp(env, "BIOS: ALL INPUTS ENGAGED (MIC=ON DESK=ON CAM=ON)\r\n");
            break;
        case BC_CMD_REC_START:
            env->ext_status_bits |= BC_EXT_RECORDING;
            set_resp(env, "BIOS[SIM]: REC STARTED (LOCAL MPEG-TS)\r\n");
            break;
        case BC_CMD_REC_STOP:
            env->ext_status_bits &= (uint8_t)~BC_EXT_RECORDING;
            set_resp(env, "BIOS[SIM]: REC STOPPED\r\n");
            break;
        case BC_CMD_REC_STATUS:
            set_resp(env, (env->ext_status_bits & BC_EXT_RECORDING)
                              ? "BIOS[SIM]: REC ACTIVE\r\n"
                              : "BIOS[SIM]: REC IDLE\r\n");
            break;
        case BC_CMD_PIP_LAYOUT: {
            if (!parse_pip_layout_arg(env, env->arg_buf)) {
                set_resp(env, "PIP USAGE: PIP [TL|TR|BL|BR] [S|M|L]\r\n");
                break;
            }
            char buf[128];
            snprintf(buf, sizeof(buf), "BIOS[SIM]: PIP LAYOUT -> %s %s\r\n",
                     pip_corner_str(env->pip_state), pip_size_str(env->pip_state));
            set_resp(env, buf);
            break;
        }
        case BC_CMD_PROBE:
            set_resp(env, "BIOS[SIM]: PROBE OFFLINE (ATTACH MEDIA ENGINE FOR 4-POP TLS RTT)\r\n");
            break;
        case BC_CMD_RESTORE_WINDOW:
            set_resp(env, "BIOS[SIM]: RESTORE WINDOW REQUESTED (ATTACH MEDIA ENGINE FOR PORTAL)\r\n");
            break;
        case BC_CMD_CLIP:
            set_resp(env, "BIOS[SIM]: CLIP 30S REQUESTED (ATTACH MEDIA ENGINE FOR GOP RING BUFFER)\r\n");
            break;
        case BC_CMD_TUNNEL:
            set_resp(env, "BIOS[SIM]: TUNNEL OFFLINE (ATTACH MEDIA ENGINE FOR CLOUDFLARED SHARE LINK)\r\n");
            break;
        default: {
            char buf[384];
            snprintf(buf, sizeof(buf), "BIOS[OFFLINE]: %s (%.240s)\r\n", cmd_name, env->arg_buf);
            set_resp(env, buf);
            break;
        }
    }
}

static void populate_dir_listing(cpm_env_t *env) {
    DIR *d = opendir(env->disk_a_dir);
    if (!d) {
        set_resp(env, "A: DRIVE NOT MOUNTED\r\n");
        return;
    }
    char names[64][32];
    size_t count = 0;
    struct dirent *ent;
    while ((ent = readdir(d)) != NULL && count < 64u) {
        const char *dot = strrchr(ent->d_name, '.');
        if (!dot) continue;
        if (strcasecmp(dot, ".com") != 0) continue;
        snprintf(names[count], sizeof(names[count]), "%.31s", ent->d_name);
        for (size_t i = 0; names[count][i]; i++) {
            names[count][i] = (char)toupper((unsigned char)names[count][i]);
        }
        count++;
    }
    closedir(d);

    /* Insertion sort for deterministic CP/M directory order */
    for (size_t i = 1; i < count; i++) {
        char tmp[32];
        memcpy(tmp, names[i], sizeof(tmp));
        size_t j = i;
        while (j > 0 && strcmp(names[j - 1], tmp) > 0) {
            memcpy(names[j], names[j - 1], sizeof(tmp));
            j--;
        }
        memcpy(names[j], tmp, sizeof(tmp));
    }

    char out[2048];
    size_t pos = (size_t)snprintf(out, sizeof(out), "A: DIRECTORY (CPM-CAST BROADCAST OS)\r\n");
    for (size_t i = 0; i < count && pos + 32u < sizeof(out); i++) {
        pos += (size_t)snprintf(out + pos, sizeof(out) - pos, "A: %-12s%s",
                                names[i], ((i + 1u) % 4u == 0u || i + 1u == count) ? "\r\n" : "  ");
    }
    set_resp(env, out);
}

static const char *cmd_id_to_name(uint8_t cmd_id) {
    switch (cmd_id) {
        case BC_CMD_SYNC: return "sync";
        case BC_CMD_LIVE_RTMPS: return "live_rtmps";
        case BC_CMD_LIVE_HLS: return "live_hls";
        case BC_CMD_LIVE_DUAL: return "live_dual";
        case BC_CMD_STOP: return "stop";
        case BC_CMD_SHIELD_ON: return "shield_on";
        case BC_CMD_SHIELD_OFF: return "shield_off";
        case BC_CMD_SHIELD_TOG: return "shield_toggle";
        case BC_CMD_MIC_ON: return "mic_on";
        case BC_CMD_MIC_OFF: return "mic_off";
        case BC_CMD_DESK_ON: return "desk_on";
        case BC_CMD_DESK_OFF: return "desk_off";
        case BC_CMD_CAM_ON: return "cam_on";
        case BC_CMD_CAM_OFF: return "cam_off";
        case BC_CMD_SILENT: return "silent";
        case BC_CMD_AUDIO_ALL: return "all_inputs";
        case BC_CMD_PICK_WINDOW: return "pick_window";
        case BC_CMD_YT_FAILOVER: return "yt_failover";
        case BC_CMD_AUDIT: return "audit";
        case BC_CMD_SET_OVERLAY: return "set_overlay";
        case BC_CMD_DIR_LIST: return "dir";
        case BC_CMD_YT_STATUS: return "yt_status";
        case BC_CMD_DISPATCH_ARG: return "dispatch_arg";
        case BC_CMD_REC_START: return "rec_start";
        case BC_CMD_REC_STOP: return "rec_stop";
        case BC_CMD_REC_STATUS: return "rec_status";
        case BC_CMD_PIP_LAYOUT: return "pip_layout";
        case BC_CMD_PROBE: return "probe";
        case BC_CMD_RESTORE_WINDOW: return "restore_window";
        case BC_CMD_LIVE_UPLOAD: return "live_upload";
        case BC_CMD_CLIP: return "clip_30s";
        case BC_CMD_TUNNEL: return "tunnel";
        default: return "unknown";
    }
}

static uint8_t bios_port_in(z80_cpu_t *cpu, uint8_t port, void *ctx) {
    (void)cpu;
    cpm_env_t *env = (cpm_env_t *)ctx;
    switch (port) {
        case PORT_BC_STATUS: return env->status_bits;
        case PORT_BC_FPS: return env->fps;
        case PORT_BC_KBPS_LO: return (uint8_t)(env->kbps & 0xFFu);
        case PORT_BC_KBPS_HI: return (uint8_t)(env->kbps >> 8);
        case PORT_BC_DROPPED: return env->dropped;
        case PORT_BC_TRANSPORT: return env->transport_mode;
        case PORT_BC_AUDIO_PEAK: return env->audio_peak;
        case PORT_BC_EXT_STATUS: return env->ext_status_bits;
        case PORT_BC_PIP_STATE: return env->pip_state;
        case PORT_BC_RESP_BYTE:
            if (env->resp_pos < env->resp_len) {
                return (uint8_t)env->resp_buf[env->resp_pos++];
            }
            return 0u;
        default:
            return 0xFFu;
    }
}

static void bios_port_out(z80_cpu_t *cpu, uint8_t port, uint8_t val, void *ctx) {
    cpm_env_t *env = (cpm_env_t *)ctx;
    if (port == PORT_BC_ARG_BYTE) {
        if (val == 0u) {
            env->arg_buf[env->arg_len] = '\0';
        } else if (env->arg_len + 1u < CPM_ARG_MAX) {
            env->arg_buf[env->arg_len++] = (char)val;
            env->arg_buf[env->arg_len] = '\0';
        }
        return;
    }
    if (port == PORT_BC_LATCH_DMA) {
        uint8_t len = cpu->mem[CPM_DEFAULT_DMA];
        if (len > 127u) len = 127u;
        size_t i = 0;
        while (i < len && cpu->mem[CPM_DEFAULT_DMA + 1u + i] == ' ') i++;
        size_t out_i = 0;
        while (i < len && out_i + 1u < CPM_ARG_MAX) {
            env->arg_buf[out_i++] = (char)cpu->mem[CPM_DEFAULT_DMA + 1u + i++];
        }
        while (out_i > 0 && (env->arg_buf[out_i - 1u] == ' ' || env->arg_buf[out_i - 1u] == '\r' || env->arg_buf[out_i - 1u] == '\n')) {
            out_i--;
        }
        env->arg_buf[out_i] = '\0';
        env->arg_len = out_i;
        return;
    }
    if (port == PORT_BC_CMD) {
        if (val == BC_CMD_DIR_LIST) {
            populate_dir_listing(env);
        } else {
            const char *cname = cmd_id_to_name(val);
            if (!bios_ipc_call(env, cname, env->arg_buf)) {
                handle_local_fallback(env, val, cname);
            }
        }
        env->arg_len = 0u;
        env->arg_buf[0] = '\0';
    }
}

static bool cpm_addr_trap(z80_cpu_t *cpu, uint16_t addr, void *ctx) {
    cpm_env_t *env = (cpm_env_t *)ctx;

    if (addr == CPM_BIOS_TRAP || addr == CPM_WARM_BOOT_ADDR) {
        env->warm_boot_requested = true;
        cpu->halted = true;
        return true;
    }

    if (addr == CPM_BDOS_TRAP) {
        uint8_t fn = cpu->c;
        uint16_t de = (uint16_t)((cpu->d << 8) | cpu->e);
        switch (fn) {
            case 0u: /* P_TERMCPM - Warm Boot */
                env->warm_boot_requested = true;
                cpu->halted = true;
                return true;
            case 1u: /* C_READ */
                cpu->a = 0x0Du;
                cpu->l = cpu->a;
                break;
            case 2u: /* C_WRITE */
                console_emit_char(env, (char)cpu->e);
                break;
            case 6u: /* C_RAWIO */
                if (cpu->e == 0xFFu) {
                    cpu->a = 0u;
                } else {
                    console_emit_char(env, (char)cpu->e);
                }
                break;
            case 9u: { /* C_WRITESTR ($ terminated) */
                uint16_t p = de;
                for (size_t guard = 0; guard < 8192u; guard++) {
                    uint8_t ch = cpu->mem[p++];
                    if (ch == '$') break;
                    console_emit_char(env, (char)ch);
                }
                break;
            }
            case 11u: /* C_STAT */
                cpu->a = 0u;
                cpu->l = 0u;
                break;
            case 12u: /* S_BDOSVER: CP/M 2.2 */
                cpu->h = 0x00u;
                cpu->l = 0x22u;
                cpu->a = 0x22u;
                cpu->b = 0x00u;
                break;
            default:
                cpu->a = 0xFFu;
                cpu->l = 0xFFu;
                break;
        }
        /* Return from BDOS CALL */
        uint8_t lo = cpu->mem[cpu->sp++];
        uint8_t hi = cpu->mem[cpu->sp++];
        cpu->pc = (uint16_t)(lo | ((uint16_t)hi << 8));
        return true;
    }

    return false;
}

void cpm_env_init(cpm_env_t *env, const char *disk_a_dir, const char *ipc_socket_path) {
    memset(env, 0, sizeof(*env));
    snprintf(env->disk_a_dir, sizeof(env->disk_a_dir), "%s", disk_a_dir ? disk_a_dir : "disk_a");
    if (ipc_socket_path) {
        snprintf(env->ipc_socket_path, sizeof(env->ipc_socket_path), "%s", ipc_socket_path);
    }
    env->status_bits = BC_ST_MIC | BC_ST_DESK;
    env->ext_status_bits = 0u;
    env->pip_state = BC_PIP_DEFAULT_STATE;
}

void cpm_setup_memory(z80_cpu_t *cpu, cpm_env_t *env) {
    z80_reset(cpu);
    memset(cpu->mem, 0, Z80_MEM_SIZE);

    /* Page Zero: 0x0000 JP CPM_BIOS_TRAP (Warm Boot) */
    cpu->mem[0x0000u] = 0xC3u;
    cpu->mem[0x0001u] = (uint8_t)(CPM_BIOS_TRAP & 0xFFu);
    cpu->mem[0x0002u] = (uint8_t)(CPM_BIOS_TRAP >> 8);

    /* 0x0005 JP CPM_BDOS_TRAP (BDOS Entry) */
    cpu->mem[0x0005u] = 0xC3u;
    cpu->mem[0x0006u] = (uint8_t)(CPM_BDOS_TRAP & 0xFFu);
    cpu->mem[0x0007u] = (uint8_t)(CPM_BDOS_TRAP >> 8);

    /* Stack top below BDOS with 0x0000 warm-boot return address pushed */
    cpu->sp = 0xEFFEu;
    cpu->mem[0xEFFEu] = 0x00u;
    cpu->mem[0xEFFFu] = 0x00u;
    cpu->pc = CPM_TPA_START;

    cpu->port_in = bios_port_in;
    cpu->port_out = bios_port_out;
    cpu->addr_trap = cpm_addr_trap;
    cpu->ctx = env;

    env->warm_boot_requested = false;
    env->resp_len = 0;
    env->resp_pos = 0;
    env->arg_len = 0;
    env->arg_buf[0] = '\0';
}

static void populate_fcb_and_dma(z80_cpu_t *cpu, const char *args) {
    memset(&cpu->mem[CPM_DEFAULT_FCB], ' ', 36u);
    cpu->mem[CPM_DEFAULT_FCB] = 0u;

    memset(&cpu->mem[CPM_DEFAULT_DMA], 0, 128u);
    if (!args || args[0] == '\0') {
        cpu->mem[CPM_DEFAULT_DMA] = 0u;
        return;
    }

    char tail[127];
    int n = snprintf(tail, sizeof(tail), " %s", args);
    if (n < 0) n = 0;
    if (n > 126) n = 126;
    cpu->mem[CPM_DEFAULT_DMA] = (uint8_t)n;
    memcpy(&cpu->mem[CPM_DEFAULT_DMA + 1u], tail, (size_t)n);

    /* Copy first token uppercase into default FCB[1..8] */
    const char *p = args;
    while (*p == ' ') p++;
    size_t j = 0;
    while (*p != '\0' && *p != ' ' && *p != '.' && j < 8u) {
        cpu->mem[CPM_DEFAULT_FCB + 1u + j] = (uint8_t)toupper((unsigned char)*p);
        j++;
        p++;
    }
}

bool cpm_load_com(z80_cpu_t *cpu, cpm_env_t *env, const char *prog_name, const char *args) {
    char clean[32];
    size_t j = 0;
    for (size_t i = 0; prog_name[i] != '\0' && j + 1u < sizeof(clean); i++) {
        unsigned char c = (unsigned char)prog_name[i];
        if (isalnum(c) || c == '_' || c == '-') {
            clean[j++] = (char)toupper(c);
        }
    }
    clean[j] = '\0';
    if (clean[0] == '\0') return false;

    /* Try UPPERCASE.COM then lowercase.com */
    char path[768];
    FILE *f = NULL;
    snprintf(path, sizeof(path), "%s/%s.COM", env->disk_a_dir, clean);
    f = fopen(path, "rb");
    if (!f) {
        for (size_t i = 0; clean[i]; i++) clean[i] = (char)tolower((unsigned char)clean[i]);
        snprintf(path, sizeof(path), "%s/%s.com", env->disk_a_dir, clean);
        f = fopen(path, "rb");
    }
    if (!f) return false;

    cpm_setup_memory(cpu, env);
    size_t max_com = CPM_BDOS_TRAP - CPM_TPA_START - 256u;
    size_t rd = fread(&cpu->mem[CPM_TPA_START], 1u, max_com, f);
    fclose(f);
    if (rd == 0u) return false;

    populate_fcb_and_dma(cpu, args);
    return true;
}

int cpm_exec_command_line(z80_cpu_t *cpu, cpm_env_t *env, const char *cmdline, uint64_t max_steps) {
    env->out_len = 0;
    env->out_buf[0] = '\0';

    if (!cmdline) return 0;
    while (*cmdline == ' ' || *cmdline == '\t') cmdline++;
    if (*cmdline == '\0') return 0;

    /* Strip optional A: drive prefix */
    if ((cmdline[0] == 'A' || cmdline[0] == 'a') && cmdline[1] == ':') {
        cmdline += 2;
    }

    char cmd[64];
    size_t ci = 0;
    while (cmdline[ci] != '\0' && !isspace((unsigned char)cmdline[ci]) && ci + 1u < sizeof(cmd)) {
        cmd[ci] = (char)toupper((unsigned char)cmdline[ci]);
        ci++;
    }
    cmd[ci] = '\0';

    /* Strip .COM suffix if user typed STATUS.COM */
    if (ci > 4u && strcmp(cmd + ci - 4u, ".COM") == 0) {
        cmd[ci - 4u] = '\0';
    }

    const char *args = cmdline + ci;
    while (*args == ' ' || *args == '\t') args++;

    if (strcmp(cmd, "EXIT") == 0 || strcmp(cmd, "QUIT") == 0 || strcmp(cmd, "BYE") == 0) {
        return 2;
    }

    if (!cpm_load_com(cpu, env, cmd, args)) {
        char msg[160];
        snprintf(msg, sizeof(msg), "%s?\r\n", cmd);
        for (size_t i = 0; msg[i]; i++) console_emit_char(env, msg[i]);
        return 1;
    }

    z80_run_bounded(cpu, max_steps > 0u ? max_steps : 500000u);
    if (!cpu->halted && !env->warm_boot_requested) {
        const char *wd = "\r\n[WATCHDOG HALT: Z80 STEP BUDGET EXCEEDED]\r\n";
        for (size_t i = 0; wd[i]; i++) console_emit_char(env, wd[i]);
        return 3;
    }
    return 0;
}
