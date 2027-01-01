#include "z80.h"

#include <string.h>

static uint8_t parity_even(uint8_t v) {
    v ^= (uint8_t)(v >> 4);
    v ^= (uint8_t)(v >> 2);
    v ^= (uint8_t)(v >> 1);
    return (v & 1u) ? 0u : Z80_FLAG_PV;
}

static uint8_t szp_flags(uint8_t v) {
    uint8_t fl = parity_even(v);
    if (v == 0u) fl |= Z80_FLAG_Z;
    if (v & 0x80u) fl |= Z80_FLAG_S;
    return fl;
}

static inline uint16_t get_bc(const z80_cpu_t *c) { return (uint16_t)((c->b << 8) | c->c); }
static inline uint16_t get_de(const z80_cpu_t *c) { return (uint16_t)((c->d << 8) | c->e); }
static inline uint16_t get_hl(const z80_cpu_t *c) { return (uint16_t)((c->h << 8) | c->l); }
static inline uint16_t get_af(const z80_cpu_t *c) { return (uint16_t)((c->a << 8) | c->f); }

static inline void set_bc(z80_cpu_t *c, uint16_t v) { c->b = (uint8_t)(v >> 8); c->c = (uint8_t)(v & 0xFFu); }
static inline void set_de(z80_cpu_t *c, uint16_t v) { c->d = (uint8_t)(v >> 8); c->e = (uint8_t)(v & 0xFFu); }
static inline void set_hl(z80_cpu_t *c, uint16_t v) { c->h = (uint8_t)(v >> 8); c->l = (uint8_t)(v & 0xFFu); }
static inline void set_af(z80_cpu_t *c, uint16_t v) { c->a = (uint8_t)(v >> 8); c->f = (uint8_t)(v & 0xFFu); }

void z80_init(z80_cpu_t *cpu) {
    memset(cpu, 0, sizeof(*cpu));
}

void z80_reset(z80_cpu_t *cpu) {
    cpu->a = cpu->f = cpu->b = cpu->c = cpu->d = cpu->e = cpu->h = cpu->l = 0;
    cpu->a2 = cpu->f2 = cpu->b2 = cpu->c2 = cpu->d2 = cpu->e2 = cpu->h2 = cpu->l2 = 0;
    cpu->ix = cpu->iy = 0;
    cpu->sp = 0xEFFF;
    cpu->pc = 0x0100;
    cpu->i = cpu->r = 0;
    cpu->iff1 = cpu->iff2 = false;
    cpu->halted = false;
    cpu->faulted = false;
    cpu->last_opcode = 0;
    cpu->cycles = 0;
    cpu->steps = 0;
}

uint8_t z80_rd(const z80_cpu_t *cpu, uint16_t addr) {
    return cpu->mem[addr];
}

void z80_wr(z80_cpu_t *cpu, uint16_t addr, uint8_t val) {
    cpu->mem[addr] = val;
}

uint16_t z80_rd16(const z80_cpu_t *cpu, uint16_t addr) {
    return (uint16_t)(cpu->mem[addr] | ((uint16_t)cpu->mem[(uint16_t)(addr + 1u)] << 8));
}

void z80_wr16(z80_cpu_t *cpu, uint16_t addr, uint16_t val) {
    cpu->mem[addr] = (uint8_t)(val & 0xFFu);
    cpu->mem[(uint16_t)(addr + 1u)] = (uint8_t)(val >> 8);
}

static inline uint8_t fetch8(z80_cpu_t *cpu) {
    uint8_t v = cpu->mem[cpu->pc];
    cpu->pc = (uint16_t)(cpu->pc + 1u);
    return v;
}

static inline uint16_t fetch16(z80_cpu_t *cpu) {
    uint8_t lo = fetch8(cpu);
    uint8_t hi = fetch8(cpu);
    return (uint16_t)(lo | ((uint16_t)hi << 8));
}

static inline void push16(z80_cpu_t *cpu, uint16_t val) {
    cpu->sp = (uint16_t)(cpu->sp - 1u);
    cpu->mem[cpu->sp] = (uint8_t)(val >> 8);
    cpu->sp = (uint16_t)(cpu->sp - 1u);
    cpu->mem[cpu->sp] = (uint8_t)(val & 0xFFu);
}

static inline uint16_t pop16(z80_cpu_t *cpu) {
    uint8_t lo = cpu->mem[cpu->sp];
    cpu->sp = (uint16_t)(cpu->sp + 1u);
    uint8_t hi = cpu->mem[cpu->sp];
    cpu->sp = (uint16_t)(cpu->sp + 1u);
    return (uint16_t)(lo | ((uint16_t)hi << 8));
}

static uint16_t get_rp(const z80_cpu_t *c, uint8_t idx, int xy) {
    switch (idx & 3u) {
        case 0: return get_bc(c);
        case 1: return get_de(c);
        case 2: return xy == 1 ? c->ix : (xy == 2 ? c->iy : get_hl(c));
        default: return c->sp;
    }
}

static void set_rp(z80_cpu_t *c, uint8_t idx, uint16_t v, int xy) {
    switch (idx & 3u) {
        case 0: set_bc(c, v); break;
        case 1: set_de(c, v); break;
        case 2:
            if (xy == 1) c->ix = v;
            else if (xy == 2) c->iy = v;
            else set_hl(c, v);
            break;
        default: c->sp = v; break;
    }
}

static uint16_t get_rp2(const z80_cpu_t *c, uint8_t idx, int xy) {
    if ((idx & 3u) == 3u) return get_af(c);
    return get_rp(c, idx, xy);
}

static void set_rp2(z80_cpu_t *c, uint8_t idx, uint16_t v, int xy) {
    if ((idx & 3u) == 3u) set_af(c, v);
    else set_rp(c, idx, v, xy);
}

static uint16_t eff_hl_addr(z80_cpu_t *c, int xy, bool *disp_fetched, int8_t *disp_val) {
    if (xy == 0) return get_hl(c);
    if (!*disp_fetched) {
        *disp_val = (int8_t)fetch8(c);
        *disp_fetched = true;
    }
    uint16_t base = (xy == 1) ? c->ix : c->iy;
    return (uint16_t)(base + (int16_t)(*disp_val));
}

static uint8_t get_r(z80_cpu_t *c, uint8_t idx, int xy, bool *df, int8_t *dv) {
    switch (idx & 7u) {
        case 0: return c->b;
        case 1: return c->c;
        case 2: return c->d;
        case 3: return c->e;
        case 4: return xy == 1 ? (uint8_t)(c->ix >> 8) : (xy == 2 ? (uint8_t)(c->iy >> 8) : c->h);
        case 5: return xy == 1 ? (uint8_t)(c->ix & 0xFFu) : (xy == 2 ? (uint8_t)(c->iy & 0xFFu) : c->l);
        case 6: return c->mem[eff_hl_addr(c, xy, df, dv)];
        default: return c->a;
    }
}

static void set_r(z80_cpu_t *c, uint8_t idx, uint8_t v, int xy, bool *df, int8_t *dv) {
    switch (idx & 7u) {
        case 0: c->b = v; break;
        case 1: c->c = v; break;
        case 2: c->d = v; break;
        case 3: c->e = v; break;
        case 4:
            if (xy == 1) c->ix = (uint16_t)((v << 8) | (c->ix & 0xFFu));
            else if (xy == 2) c->iy = (uint16_t)((v << 8) | (c->iy & 0xFFu));
            else c->h = v;
            break;
        case 5:
            if (xy == 1) c->ix = (uint16_t)((c->ix & 0xFF00u) | v);
            else if (xy == 2) c->iy = (uint16_t)((c->iy & 0xFF00u) | v);
            else c->l = v;
            break;
        case 6: c->mem[eff_hl_addr(c, xy, df, dv)] = v; break;
        default: c->a = v; break;
    }
}

static bool cond_true(const z80_cpu_t *c, uint8_t cc) {
    switch (cc & 7u) {
        case 0: return (c->f & Z80_FLAG_Z) == 0u;   /* NZ */
        case 1: return (c->f & Z80_FLAG_Z) != 0u;   /* Z */
        case 2: return (c->f & Z80_FLAG_C) == 0u;   /* NC */
        case 3: return (c->f & Z80_FLAG_C) != 0u;   /* C */
        case 4: return (c->f & Z80_FLAG_PV) == 0u;  /* PO */
        case 5: return (c->f & Z80_FLAG_PV) != 0u;  /* PE */
        case 6: return (c->f & Z80_FLAG_S) == 0u;   /* P */
        default: return (c->f & Z80_FLAG_S) != 0u;  /* M */
    }
}

static void alu_add(z80_cpu_t *c, uint8_t val, uint8_t carry) {
    uint16_t a = c->a;
    uint16_t res = a + val + carry;
    uint8_t r8 = (uint8_t)(res & 0xFFu);
    uint8_t fl = 0u;
    if (r8 == 0u) fl |= Z80_FLAG_Z;
    if (r8 & 0x80u) fl |= Z80_FLAG_S;
    if (res > 0xFFu) fl |= Z80_FLAG_C;
    if (((a & 0x0Fu) + (val & 0x0Fu) + carry) > 0x0Fu) fl |= Z80_FLAG_H;
    if ((~(a ^ val) & (a ^ r8) & 0x80u) != 0u) fl |= Z80_FLAG_PV;
    c->a = r8;
    c->f = fl;
}

static void alu_sub(z80_cpu_t *c, uint8_t val, uint8_t carry, bool store) {
    uint16_t a = c->a;
    uint16_t sub = (uint16_t)val + carry;
    uint16_t res = (uint16_t)(a - sub);
    uint8_t r8 = (uint8_t)(res & 0xFFu);
    uint8_t fl = Z80_FLAG_N;
    if (r8 == 0u) fl |= Z80_FLAG_Z;
    if (r8 & 0x80u) fl |= Z80_FLAG_S;
    if (a < sub) fl |= Z80_FLAG_C;
    if ((int)(a & 0x0Fu) - (int)(val & 0x0Fu) - (int)carry < 0) fl |= Z80_FLAG_H;
    if (((a ^ val) & (a ^ r8) & 0x80u) != 0u) fl |= Z80_FLAG_PV;
    if (store) c->a = r8;
    c->f = fl;
}

static void alu_op(z80_cpu_t *c, uint8_t op, uint8_t val) {
    switch (op & 7u) {
        case 0: alu_add(c, val, 0u); break;
        case 1: alu_add(c, val, (c->f & Z80_FLAG_C) ? 1u : 0u); break;
        case 2: alu_sub(c, val, 0u, true); break;
        case 3: alu_sub(c, val, (c->f & Z80_FLAG_C) ? 1u : 0u, true); break;
        case 4: c->a &= val; c->f = (uint8_t)(szp_flags(c->a) | Z80_FLAG_H); break;
        case 5: c->a ^= val; c->f = szp_flags(c->a); break;
        case 6: c->a |= val; c->f = szp_flags(c->a); break;
        default: alu_sub(c, val, 0u, false); break;
    }
}

static uint8_t inc8(z80_cpu_t *c, uint8_t v) {
    uint8_t r = (uint8_t)(v + 1u);
    uint8_t fl = (uint8_t)(c->f & Z80_FLAG_C);
    if (r == 0u) fl |= Z80_FLAG_Z;
    if (r & 0x80u) fl |= Z80_FLAG_S;
    if ((v & 0x0Fu) == 0x0Fu) fl |= Z80_FLAG_H;
    if (v == 0x7Fu) fl |= Z80_FLAG_PV;
    c->f = fl;
    return r;
}

static uint8_t dec8(z80_cpu_t *c, uint8_t v) {
    uint8_t r = (uint8_t)(v - 1u);
    uint8_t fl = (uint8_t)((c->f & Z80_FLAG_C) | Z80_FLAG_N);
    if (r == 0u) fl |= Z80_FLAG_Z;
    if (r & 0x80u) fl |= Z80_FLAG_S;
    if ((v & 0x0Fu) == 0x00u) fl |= Z80_FLAG_H;
    if (v == 0x80u) fl |= Z80_FLAG_PV;
    c->f = fl;
    return r;
}

static void exec_cb(z80_cpu_t *c, int xy) {
    bool df = false;
    int8_t dv = 0;
    uint16_t addr = 0;
    if (xy != 0) {
        addr = eff_hl_addr(c, xy, &df, &dv);
    }
    uint8_t op = fetch8(c);
    uint8_t x = (uint8_t)(op >> 6);
    uint8_t y = (uint8_t)((op >> 3) & 7u);
    uint8_t z = (uint8_t)(op & 7u);

    uint8_t v = (xy != 0) ? c->mem[addr] : get_r(c, z, 0, &df, &dv);
    if (x == 0u) {
        uint8_t carry = (c->f & Z80_FLAG_C) ? 1u : 0u;
        uint8_t nc = 0u;
        switch (y) {
            case 0: nc = (v >> 7) & 1u; v = (uint8_t)((v << 1) | nc); break;
            case 1: nc = v & 1u; v = (uint8_t)((v >> 1) | (nc << 7)); break;
            case 2: nc = (v >> 7) & 1u; v = (uint8_t)((v << 1) | carry); break;
            case 3: nc = v & 1u; v = (uint8_t)((v >> 1) | (carry << 7)); break;
            case 4: nc = (v >> 7) & 1u; v = (uint8_t)(v << 1); break;
            case 5: nc = v & 1u; v = (uint8_t)((v >> 1) | (v & 0x80u)); break;
            case 6: nc = (v >> 7) & 1u; v = (uint8_t)((v << 1) | 1u); break;
            default: nc = v & 1u; v = (uint8_t)(v >> 1); break;
        }
        c->f = (uint8_t)(szp_flags(v) | (nc ? Z80_FLAG_C : 0u));
        if (xy != 0) {
            c->mem[addr] = v;
            if (z != 6u) set_r(c, z, v, 0, &df, &dv);
        } else {
            set_r(c, z, v, 0, &df, &dv);
        }
    } else if (x == 1u) {
        uint8_t bit = (uint8_t)(v & (1u << y));
        uint8_t fl = (uint8_t)((c->f & Z80_FLAG_C) | Z80_FLAG_H);
        if (bit == 0u) fl |= (Z80_FLAG_Z | Z80_FLAG_PV);
        if (y == 7u && bit != 0u) fl |= Z80_FLAG_S;
        c->f = fl;
    } else if (x == 2u) {
        v = (uint8_t)(v & ~(1u << y));
        if (xy != 0) c->mem[addr] = v;
        else set_r(c, z, v, 0, &df, &dv);
    } else {
        v = (uint8_t)(v | (1u << y));
        if (xy != 0) c->mem[addr] = v;
        else set_r(c, z, v, 0, &df, &dv);
    }
    c->cycles += 8;
}

static void exec_ed(z80_cpu_t *c) {
    uint8_t op = fetch8(c);
    bool df = false;
    int8_t dv = 0;

    if ((op & 0xC7u) == 0x40u) {
        /* IN r, (C) */
        uint8_t y = (uint8_t)((op >> 3) & 7u);
        uint8_t val = c->port_in ? c->port_in(c, c->c, c->ctx) : 0xFFu;
        if (y != 6u) set_r(c, y, val, 0, &df, &dv);
        c->f = (uint8_t)((c->f & Z80_FLAG_C) | szp_flags(val));
        c->cycles += 12;
        return;
    }
    if ((op & 0xC7u) == 0x41u) {
        /* OUT (C), r */
        uint8_t y = (uint8_t)((op >> 3) & 7u);
        uint8_t val = (y == 6u) ? 0u : get_r(c, y, 0, &df, &dv);
        if (c->port_out) c->port_out(c, c->c, val, c->ctx);
        c->cycles += 12;
        return;
    }
    if ((op & 0xCFu) == 0x42u) {
        /* SBC HL, rp */
        uint16_t hl = get_hl(c);
        uint16_t v = get_rp(c, (uint8_t)((op >> 4) & 3u), 0);
        uint16_t cy = (c->f & Z80_FLAG_C) ? 1u : 0u;
        uint32_t res = (uint32_t)hl - (uint32_t)v - (uint32_t)cy;
        uint16_t r16 = (uint16_t)(res & 0xFFFFu);
        uint8_t fl = Z80_FLAG_N;
        if (r16 == 0u) fl |= Z80_FLAG_Z;
        if (r16 & 0x8000u) fl |= Z80_FLAG_S;
        if (res & 0x10000u) fl |= Z80_FLAG_C;
        if (((hl & 0x0FFFu) < (v & 0x0FFFu) + cy)) fl |= Z80_FLAG_H;
        if (((hl ^ v) & (hl ^ r16) & 0x8000u) != 0u) fl |= Z80_FLAG_PV;
        set_hl(c, r16);
        c->f = fl;
        c->cycles += 15;
        return;
    }
    if ((op & 0xCFu) == 0x4Au) {
        /* ADC HL, rp */
        uint16_t hl = get_hl(c);
        uint16_t v = get_rp(c, (uint8_t)((op >> 4) & 3u), 0);
        uint16_t cy = (c->f & Z80_FLAG_C) ? 1u : 0u;
        uint32_t res = (uint32_t)hl + (uint32_t)v + (uint32_t)cy;
        uint16_t r16 = (uint16_t)(res & 0xFFFFu);
        uint8_t fl = 0u;
        if (r16 == 0u) fl |= Z80_FLAG_Z;
        if (r16 & 0x8000u) fl |= Z80_FLAG_S;
        if (res & 0x10000u) fl |= Z80_FLAG_C;
        if (((hl & 0x0FFFu) + (v & 0x0FFFu) + cy) > 0x0FFFu) fl |= Z80_FLAG_H;
        if ((~(hl ^ v) & (hl ^ r16) & 0x8000u) != 0u) fl |= Z80_FLAG_PV;
        set_hl(c, r16);
        c->f = fl;
        c->cycles += 15;
        return;
    }
    if ((op & 0xCFu) == 0x43u) {
        /* LD (nn), rp */
        uint16_t addr = fetch16(c);
        z80_wr16(c, addr, get_rp(c, (uint8_t)((op >> 4) & 3u), 0));
        c->cycles += 20;
        return;
    }
    if ((op & 0xCFu) == 0x4Bu) {
        /* LD rp, (nn) */
        uint16_t addr = fetch16(c);
        set_rp(c, (uint8_t)((op >> 4) & 3u), z80_rd16(c, addr), 0);
        c->cycles += 20;
        return;
    }

    switch (op) {
        case 0x44: { /* NEG */
            uint8_t old = c->a;
            c->a = 0u;
            alu_sub(c, old, 0u, true);
            c->cycles += 8;
            break;
        }
        case 0x45:
        case 0x4D: /* RETN / RETI */
            c->iff1 = c->iff2;
            c->pc = pop16(c);
            c->cycles += 14;
            break;
        case 0x47: c->i = c->a; c->cycles += 9; break;
        case 0x4F: c->r = c->a; c->cycles += 9; break;
        case 0x57: c->a = c->i; c->f = (uint8_t)((c->f & Z80_FLAG_C) | (c->a == 0 ? Z80_FLAG_Z : 0) | (c->a & 0x80u ? Z80_FLAG_S : 0) | (c->iff2 ? Z80_FLAG_PV : 0)); c->cycles += 9; break;
        case 0x5F: c->a = c->r; c->f = (uint8_t)((c->f & Z80_FLAG_C) | (c->a == 0 ? Z80_FLAG_Z : 0) | (c->a & 0x80u ? Z80_FLAG_S : 0) | (c->iff2 ? Z80_FLAG_PV : 0)); c->cycles += 9; break;
        case 0xA0: case 0xB0: { /* LDI / LDIR */
            uint16_t hl = get_hl(c), de = get_de(c), bc = get_bc(c);
            c->mem[de] = c->mem[hl];
            hl = (uint16_t)(hl + 1u);
            de = (uint16_t)(de + 1u);
            bc = (uint16_t)(bc - 1u);
            set_hl(c, hl); set_de(c, de); set_bc(c, bc);
            c->f = (uint8_t)((c->f & (Z80_FLAG_S | Z80_FLAG_Z | Z80_FLAG_C)) | (bc != 0u ? Z80_FLAG_PV : 0u));
            if (op == 0xB0 && bc != 0u) {
                c->pc = (uint16_t)(c->pc - 2u);
                c->cycles += 21;
            } else {
                c->cycles += 16;
            }
            break;
        }
        case 0xA8: case 0xB8: { /* LDD / LDDR */
            uint16_t hl = get_hl(c), de = get_de(c), bc = get_bc(c);
            c->mem[de] = c->mem[hl];
            hl = (uint16_t)(hl - 1u);
            de = (uint16_t)(de - 1u);
            bc = (uint16_t)(bc - 1u);
            set_hl(c, hl); set_de(c, de); set_bc(c, bc);
            c->f = (uint8_t)((c->f & (Z80_FLAG_S | Z80_FLAG_Z | Z80_FLAG_C)) | (bc != 0u ? Z80_FLAG_PV : 0u));
            if (op == 0xB8 && bc != 0u) {
                c->pc = (uint16_t)(c->pc - 2u);
                c->cycles += 21;
            } else {
                c->cycles += 16;
            }
            break;
        }
        case 0xA1: case 0xB1: { /* CPI / CPIR */
            uint16_t hl = get_hl(c), bc = get_bc(c);
            uint8_t v = c->mem[hl];
            uint8_t res = (uint8_t)(c->a - v);
            hl = (uint16_t)(hl + 1u);
            bc = (uint16_t)(bc - 1u);
            set_hl(c, hl); set_bc(c, bc);
            uint8_t fl = (uint8_t)((c->f & Z80_FLAG_C) | Z80_FLAG_N);
            if (res == 0u) fl |= Z80_FLAG_Z;
            if (res & 0x80u) fl |= Z80_FLAG_S;
            if ((c->a & 0x0Fu) < (v & 0x0Fu)) fl |= Z80_FLAG_H;
            if (bc != 0u) fl |= Z80_FLAG_PV;
            c->f = fl;
            if (op == 0xB1 && bc != 0u && res != 0u) {
                c->pc = (uint16_t)(c->pc - 2u);
                c->cycles += 21;
            } else {
                c->cycles += 16;
            }
            break;
        }
        default:
            /* Treat unimplemented IM 0/1/2 or benign ED NOPs safely */
            c->cycles += 8;
            break;
    }
}

bool z80_step(z80_cpu_t *cpu) {
    if (cpu->halted || cpu->faulted) {
        return false;
    }

    /* Check CP/M BDOS/BIOS entry traps before executing */
    if (cpu->addr_trap && cpu->addr_trap(cpu, cpu->pc, cpu->ctx)) {
        cpu->steps++;
        return !cpu->halted && !cpu->faulted;
    }

    int xy = 0;
    uint8_t op = fetch8(cpu);
    while (op == 0xDDu || op == 0xFDu) {
        xy = (op == 0xDDu) ? 1 : 2;
        op = fetch8(cpu);
    }

    cpu->last_opcode = op;
    cpu->steps++;

    if (op == 0xCBu) {
        exec_cb(cpu, xy);
        return true;
    }
    if (op == 0xEDu) {
        exec_ed(cpu);
        return true;
    }

    uint8_t x = (uint8_t)(op >> 6);
    uint8_t y = (uint8_t)((op >> 3) & 7u);
    uint8_t z = (uint8_t)(op & 7u);
    uint8_t p = (uint8_t)(y >> 1);
    uint8_t q = (uint8_t)(y & 1u);
    bool df = false;
    int8_t dv = 0;

    if (x == 1u) {
        if (op == 0x76u) {
            cpu->halted = true;
            cpu->cycles += 4;
            return false;
        }
        /* LD r[y], r[z] */
        if (y == 6u || z == 6u) {
            uint16_t addr = eff_hl_addr(cpu, xy, &df, &dv);
            if (y == 6u) {
                cpu->mem[addr] = get_r(cpu, z, 0, &df, &dv);
            } else {
                set_r(cpu, y, cpu->mem[addr], 0, &df, &dv);
            }
            cpu->cycles += 7;
        } else {
            uint8_t v = get_r(cpu, z, xy, &df, &dv);
            set_r(cpu, y, v, xy, &df, &dv);
            cpu->cycles += 4;
        }
        return true;
    }

    if (x == 2u) {
        uint8_t v = get_r(cpu, z, xy, &df, &dv);
        alu_op(cpu, y, v);
        cpu->cycles += (z == 6u ? 7u : 4u);
        return true;
    }

    if (x == 0u) {
        switch (z) {
            case 0u:
                switch (y) {
                    case 0u: /* NOP */ cpu->cycles += 4; break;
                    case 1u: { /* EX AF, AF' */
                        uint8_t ta = cpu->a, tf = cpu->f;
                        cpu->a = cpu->a2; cpu->f = cpu->f2;
                        cpu->a2 = ta; cpu->f2 = tf;
                        cpu->cycles += 4;
                        break;
                    }
                    case 2u: { /* DJNZ e */
                        int8_t e = (int8_t)fetch8(cpu);
                        cpu->b = (uint8_t)(cpu->b - 1u);
                        if (cpu->b != 0u) {
                            cpu->pc = (uint16_t)(cpu->pc + (int16_t)e);
                            cpu->cycles += 13;
                        } else {
                            cpu->cycles += 8;
                        }
                        break;
                    }
                    case 3u: { /* JR e */
                        int8_t e = (int8_t)fetch8(cpu);
                        cpu->pc = (uint16_t)(cpu->pc + (int16_t)e);
                        cpu->cycles += 12;
                        break;
                    }
                    default: { /* JR cc, e */
                        int8_t e = (int8_t)fetch8(cpu);
                        if (cond_true(cpu, (uint8_t)(y - 4u))) {
                            cpu->pc = (uint16_t)(cpu->pc + (int16_t)e);
                            cpu->cycles += 12;
                        } else {
                            cpu->cycles += 7;
                        }
                        break;
                    }
                }
                return true;

            case 1u:
                if (q == 0u) {
                    /* LD rp[p], nn */
                    set_rp(cpu, p, fetch16(cpu), xy);
                    cpu->cycles += 10;
                } else {
                    /* ADD HL/IX/IY, rp[p] */
                    uint16_t base = get_rp(cpu, 2u, xy);
                    uint16_t addv = get_rp(cpu, p, xy);
                    uint32_t res = (uint32_t)base + (uint32_t)addv;
                    uint8_t fl = (uint8_t)(cpu->f & (Z80_FLAG_S | Z80_FLAG_Z | Z80_FLAG_PV));
                    if (res & 0x10000u) fl |= Z80_FLAG_C;
                    if (((base & 0x0FFFu) + (addv & 0x0FFFu)) > 0x0FFFu) fl |= Z80_FLAG_H;
                    set_rp(cpu, 2u, (uint16_t)(res & 0xFFFFu), xy);
                    cpu->f = fl;
                    cpu->cycles += 11;
                }
                return true;

            case 2u:
                if (q == 0u) {
                    switch (p) {
                        case 0u: cpu->mem[get_bc(cpu)] = cpu->a; cpu->cycles += 7; break;
                        case 1u: cpu->mem[get_de(cpu)] = cpu->a; cpu->cycles += 7; break;
                        case 2u: z80_wr16(cpu, fetch16(cpu), get_rp(cpu, 2u, xy)); cpu->cycles += 16; break;
                        default: cpu->mem[fetch16(cpu)] = cpu->a; cpu->cycles += 13; break;
                    }
                } else {
                    switch (p) {
                        case 0u: cpu->a = cpu->mem[get_bc(cpu)]; cpu->cycles += 7; break;
                        case 1u: cpu->a = cpu->mem[get_de(cpu)]; cpu->cycles += 7; break;
                        case 2u: set_rp(cpu, 2u, z80_rd16(cpu, fetch16(cpu)), xy); cpu->cycles += 16; break;
                        default: cpu->a = cpu->mem[fetch16(cpu)]; cpu->cycles += 13; break;
                    }
                }
                return true;

            case 3u:
                if (q == 0u) set_rp(cpu, p, (uint16_t)(get_rp(cpu, p, xy) + 1u), xy);
                else set_rp(cpu, p, (uint16_t)(get_rp(cpu, p, xy) - 1u), xy);
                cpu->cycles += 6;
                return true;

            case 4u: {
                uint8_t v = get_r(cpu, y, xy, &df, &dv);
                set_r(cpu, y, inc8(cpu, v), xy, &df, &dv);
                cpu->cycles += (y == 6u ? 11u : 4u);
                return true;
            }
            case 5u: {
                uint8_t v = get_r(cpu, y, xy, &df, &dv);
                set_r(cpu, y, dec8(cpu, v), xy, &df, &dv);
                cpu->cycles += (y == 6u ? 11u : 4u);
                return true;
            }
            case 6u: {
                /* LD r[y], n (note: for (IX+d), n, displacement comes before immediate n) */
                if (y == 6u && xy != 0) {
                    uint16_t addr = eff_hl_addr(cpu, xy, &df, &dv);
                    cpu->mem[addr] = fetch8(cpu);
                    cpu->cycles += 19;
                } else {
                    uint8_t imm = fetch8(cpu);
                    set_r(cpu, y, imm, xy, &df, &dv);
                    cpu->cycles += (y == 6u ? 10u : 7u);
                }
                return true;
            }
            default: {
                uint8_t fl = (uint8_t)(cpu->f & (Z80_FLAG_S | Z80_FLAG_Z | Z80_FLAG_PV));
                switch (y) {
                    case 0u: { /* RLCA */
                        uint8_t b7 = (cpu->a >> 7) & 1u;
                        cpu->a = (uint8_t)((cpu->a << 1) | b7);
                        cpu->f = (uint8_t)(fl | (b7 ? Z80_FLAG_C : 0u));
                        break;
                    }
                    case 1u: { /* RRCA */
                        uint8_t b0 = cpu->a & 1u;
                        cpu->a = (uint8_t)((cpu->a >> 1) | (b0 << 7));
                        cpu->f = (uint8_t)(fl | (b0 ? Z80_FLAG_C : 0u));
                        break;
                    }
                    case 2u: { /* RLA */
                        uint8_t b7 = (cpu->a >> 7) & 1u;
                        uint8_t cy = (cpu->f & Z80_FLAG_C) ? 1u : 0u;
                        cpu->a = (uint8_t)((cpu->a << 1) | cy);
                        cpu->f = (uint8_t)(fl | (b7 ? Z80_FLAG_C : 0u));
                        break;
                    }
                    case 3u: { /* RRA */
                        uint8_t b0 = cpu->a & 1u;
                        uint8_t cy = (cpu->f & Z80_FLAG_C) ? 1u : 0u;
                        cpu->a = (uint8_t)((cpu->a >> 1) | (cy << 7));
                        cpu->f = (uint8_t)(fl | (b0 ? Z80_FLAG_C : 0u));
                        break;
                    }
                    case 4u: { /* DAA */
                        uint8_t corr = 0u;
                        uint8_t cy = (cpu->f & Z80_FLAG_C) ? 1u : 0u;
                        if ((cpu->f & Z80_FLAG_H) || (cpu->a & 0x0Fu) > 9u) corr |= 0x06u;
                        if (cy || cpu->a > 0x99u) { corr |= 0x60u; cy = 1u; }
                        cpu->a = (cpu->f & Z80_FLAG_N) ? (uint8_t)(cpu->a - corr) : (uint8_t)(cpu->a + corr);
                        cpu->f = (uint8_t)(szp_flags(cpu->a) | (cpu->f & Z80_FLAG_N) | (cy ? Z80_FLAG_C : 0u));
                        break;
                    }
                    case 5u: /* CPL */
                        cpu->a = (uint8_t)(~cpu->a);
                        cpu->f = (uint8_t)((cpu->f & (Z80_FLAG_S | Z80_FLAG_Z | Z80_FLAG_PV | Z80_FLAG_C)) | Z80_FLAG_H | Z80_FLAG_N);
                        break;
                    case 6u: /* SCF */
                        cpu->f = (uint8_t)(fl | Z80_FLAG_C);
                        break;
                    default: /* CCF */
                        cpu->f = (uint8_t)(fl | ((cpu->f & Z80_FLAG_C) ? Z80_FLAG_H : Z80_FLAG_C));
                        break;
                }
                cpu->cycles += 4;
                return true;
            }
        }
    }

    /* x == 3 */
    switch (z) {
        case 0u: /* RET cc */
            if (cond_true(cpu, y)) {
                cpu->pc = pop16(cpu);
                cpu->cycles += 11;
            } else {
                cpu->cycles += 5;
            }
            return true;

        case 1u:
            if (q == 0u) {
                set_rp2(cpu, p, pop16(cpu), xy);
                cpu->cycles += 10;
            } else {
                switch (p) {
                    case 0u: cpu->pc = pop16(cpu); cpu->cycles += 10; break; /* RET */
                    case 1u: { /* EXX */
                        uint8_t t;
                        t = cpu->b; cpu->b = cpu->b2; cpu->b2 = t;
                        t = cpu->c; cpu->c = cpu->c2; cpu->c2 = t;
                        t = cpu->d; cpu->d = cpu->d2; cpu->d2 = t;
                        t = cpu->e; cpu->e = cpu->e2; cpu->e2 = t;
                        t = cpu->h; cpu->h = cpu->h2; cpu->h2 = t;
                        t = cpu->l; cpu->l = cpu->l2; cpu->l2 = t;
                        cpu->cycles += 4;
                        break;
                    }
                    case 2u: cpu->pc = get_rp(cpu, 2u, xy); cpu->cycles += 4; break; /* JP (HL/IX/IY) */
                    default: cpu->sp = get_rp(cpu, 2u, xy); cpu->cycles += 6; break; /* LD SP, HL/IX/IY */
                }
            }
            return true;

        case 2u: { /* JP cc, nn */
            uint16_t addr = fetch16(cpu);
            if (cond_true(cpu, y)) cpu->pc = addr;
            cpu->cycles += 10;
            return true;
        }

        case 3u:
            switch (y) {
                case 0u: cpu->pc = fetch16(cpu); cpu->cycles += 10; break; /* JP nn */
                case 2u: { /* OUT (n), A */
                    uint8_t port = fetch8(cpu);
                    if (cpu->port_out) cpu->port_out(cpu, port, cpu->a, cpu->ctx);
                    cpu->cycles += 11;
                    break;
                }
                case 3u: { /* IN A, (n) */
                    uint8_t port = fetch8(cpu);
                    cpu->a = cpu->port_in ? cpu->port_in(cpu, port, cpu->ctx) : 0xFFu;
                    cpu->cycles += 11;
                    break;
                }
                case 4u: { /* EX (SP), HL/IX/IY */
                    uint16_t top = z80_rd16(cpu, cpu->sp);
                    uint16_t reg = get_rp(cpu, 2u, xy);
                    z80_wr16(cpu, cpu->sp, reg);
                    set_rp(cpu, 2u, top, xy);
                    cpu->cycles += 19;
                    break;
                }
                case 5u: { /* EX DE, HL */
                    uint16_t de = get_de(cpu);
                    set_de(cpu, get_hl(cpu));
                    set_hl(cpu, de);
                    cpu->cycles += 4;
                    break;
                }
                case 6u: cpu->iff1 = cpu->iff2 = false; cpu->cycles += 4; break; /* DI */
                default: cpu->iff1 = cpu->iff2 = true; cpu->cycles += 4; break; /* EI */
            }
            return true;

        case 4u: { /* CALL cc, nn */
            uint16_t addr = fetch16(cpu);
            if (cond_true(cpu, y)) {
                push16(cpu, cpu->pc);
                cpu->pc = addr;
                cpu->cycles += 17;
            } else {
                cpu->cycles += 10;
            }
            return true;
        }

        case 5u:
            if (q == 0u) {
                push16(cpu, get_rp2(cpu, p, xy));
                cpu->cycles += 11;
            } else {
                uint16_t addr = fetch16(cpu);
                push16(cpu, cpu->pc);
                cpu->pc = addr;
                cpu->cycles += 17;
            }
            return true;

        case 6u: /* ALU A, n */
            alu_op(cpu, y, fetch8(cpu));
            cpu->cycles += 7;
            return true;

        default: /* RST y*8 */
            push16(cpu, cpu->pc);
            cpu->pc = (uint16_t)(y * 8u);
            cpu->cycles += 11;
            return true;
    }
}

uint64_t z80_run_bounded(z80_cpu_t *cpu, uint64_t max_steps) {
    uint64_t ran = 0;
    while (ran < max_steps && !cpu->halted && !cpu->faulted) {
        if (!z80_step(cpu)) break;
        ran++;
    }
    return ran;
}
