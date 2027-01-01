#define _POSIX_C_SOURCE 200809L

#include "cpm_bios.h"
#include "z80.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void print_json_escaped(const char *s) {
    putchar('"');
    for (; *s != '\0'; s++) {
        unsigned char c = (unsigned char)*s;
        if (c == '"' || c == '\\') {
            putchar('\\');
            putchar((int)c);
        } else if (c == '\n') {
            fputs("\\n", stdout);
        } else if (c == '\r') {
            /* normalize CRLF to LF for clean JSON */
        } else if (c == '\t') {
            fputs("\\t", stdout);
        } else if (c >= 0x20u && c < 0x7Fu) {
            putchar((int)c);
        }
    }
    putchar('"');
}

static void print_banner(void) {
    printf("64K CP/M 2.2 BROADCAST OS  [CPM-CAST v2.2]\n");
    printf("Nuclide Research |||  Z80 CPU + BDOS 2.2 + BIOS 0x40..0x4F\n");
    printf("Type HELP for commands, DIR for Drive A: .COM binaries, EXIT to quit.\n\n");
}

int main(int argc, char **argv) {
    const char *disk_a = "disk_a";
    const char *ipc_sock = getenv("CPMCAST_IPC_SOCK");
    const char *single_cmd = NULL;
    bool json_mode = false;
    uint64_t max_steps = 500000u;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--disk-a") == 0 && i + 1 < argc) {
            disk_a = argv[++i];
        } else if (strcmp(argv[i], "--ipc") == 0 && i + 1 < argc) {
            ipc_sock = argv[++i];
        } else if (strcmp(argv[i], "-c") == 0 && i + 1 < argc) {
            single_cmd = argv[++i];
        } else if (strcmp(argv[i], "--json") == 0) {
            json_mode = true;
        } else if (strcmp(argv[i], "--max-steps") == 0 && i + 1 < argc) {
            max_steps = (uint64_t)strtoull(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
            printf("Usage: cpm-kernel [--disk-a DIR] [--ipc SOCK] [-c CMD] [--json] [--max-steps N]\n");
            return 0;
        }
    }

    z80_cpu_t cpu;
    cpm_env_t env;
    z80_init(&cpu);
    cpm_env_init(&env, disk_a, ipc_sock ? ipc_sock : "");

    if (single_cmd != NULL) {
        env.capture_stdout = json_mode;
        int rc = cpm_exec_command_line(&cpu, &env, single_cmd, max_steps);
        if (json_mode) {
            printf("{\"rc\":%d,\"steps\":%llu,\"cycles\":%llu,\"status_bits\":%u,"
                   "\"ext_status_bits\":%u,\"pip_state\":%u,"
                   "\"fps\":%u,\"kbps\":%u,\"dropped\":%u,\"transport_mode\":%u,"
                   "\"ipc_connected\":%s,\"output\":",
                   rc,
                   (unsigned long long)cpu.steps,
                   (unsigned long long)cpu.cycles,
                   (unsigned)env.status_bits,
                   (unsigned)env.ext_status_bits,
                   (unsigned)env.pip_state,
                   (unsigned)env.fps,
                   (unsigned)env.kbps,
                   (unsigned)env.dropped,
                   (unsigned)env.transport_mode,
                   env.ipc_connected ? "true" : "false");
            print_json_escaped(env.out_buf);
            printf("}\n");
        }
        return rc == 2 ? 0 : rc;
    }

    print_banner();
    char line[512];
    for (;;) {
        printf("A>");
        fflush(stdout);
        if (!fgets(line, sizeof(line), stdin)) {
            putchar('\n');
            break;
        }
        size_t len = strlen(line);
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) {
            line[--len] = '\0';
        }
        if (len == 0) continue;
        int rc = cpm_exec_command_line(&cpu, &env, line, max_steps);
        if (rc == 2) break;
    }
    return 0;
}
