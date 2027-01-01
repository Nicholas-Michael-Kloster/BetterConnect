#ifndef CPMCAST_Z80_H
#define CPMCAST_Z80_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define Z80_MEM_SIZE 65536u

/* Flag register F bit masks */
#define Z80_FLAG_C  0x01u
#define Z80_FLAG_N  0x02u
#define Z80_FLAG_PV 0x04u
#define Z80_FLAG_H  0x10u
#define Z80_FLAG_Z  0x40u
#define Z80_FLAG_S  0x80u

typedef struct z80_cpu z80_cpu_t;

typedef uint8_t (*z80_in_fn)(z80_cpu_t *cpu, uint8_t port, void *ctx);
typedef void (*z80_out_fn)(z80_cpu_t *cpu, uint8_t port, uint8_t val, void *ctx);
typedef bool (*z80_trap_fn)(z80_cpu_t *cpu, uint16_t addr, void *ctx);

struct z80_cpu {
    /* Main register set */
    uint8_t a, f;
    uint8_t b, c;
    uint8_t d, e;
    uint8_t h, l;

    /* Alternate register set */
    uint8_t a2, f2;
    uint8_t b2, c2;
    uint8_t d2, e2;
    uint8_t h2, l2;

    /* Index, stack, program counter, refresh/interrupt */
    uint16_t ix, iy;
    uint16_t sp, pc;
    uint8_t i, r;
    bool iff1, iff2;
    bool halted;
    bool faulted;
    uint8_t last_opcode;
    uint64_t cycles;
    uint64_t steps;

    /* Flat 64KB CP/M-80 address space */
    uint8_t mem[Z80_MEM_SIZE];

    /* Host BIOS / BDOS callbacks */
    z80_in_fn port_in;
    z80_out_fn port_out;
    z80_trap_fn addr_trap;
    void *ctx;
};

void z80_init(z80_cpu_t *cpu);
void z80_reset(z80_cpu_t *cpu);
uint8_t z80_rd(const z80_cpu_t *cpu, uint16_t addr);
void z80_wr(z80_cpu_t *cpu, uint16_t addr, uint8_t val);
uint16_t z80_rd16(const z80_cpu_t *cpu, uint16_t addr);
void z80_wr16(z80_cpu_t *cpu, uint16_t addr, uint16_t val);

/* Execute one instruction; returns false if halted or faulted. */
bool z80_step(z80_cpu_t *cpu);

/* Bounded synchronous execution (Halbwachs watchdog budget). */
uint64_t z80_run_bounded(z80_cpu_t *cpu, uint64_t max_steps);

#endif /* CPMCAST_Z80_H */
