#!/usr/bin/env python3
"""Deterministic zero-dependency two-pass Z80 assembler for CP/M 2.2 .COM binaries."""

from __future__ import annotations

import os
import re
import sys
from typing import Dict, List, Tuple

REGS8 = {"B": 0, "C": 1, "D": 2, "E": 3, "H": 4, "L": 5, "(HL)": 6, "A": 7}
RP16 = {"BC": 0, "DE": 1, "HL": 2, "SP": 3}
RP16_AF = {"BC": 0, "DE": 1, "HL": 2, "AF": 3}
CONDS = {"NZ": 0, "Z": 1, "NC": 2, "C": 3, "PO": 4, "PE": 5, "P": 6, "M": 7}
JR_CONDS = {"NZ": 0x20, "Z": 0x28, "NC": 0x30, "C": 0x38}
ALU_OPS = {"ADD": 0, "ADC": 1, "SUB": 2, "SBC": 3, "AND": 4, "XOR": 5, "OR": 6, "CP": 7}


def strip_comment(line: str) -> str:
    in_str = None
    out = []
    for ch in line:
        if in_str:
            out.append(ch)
            if ch == in_str:
                in_str = None
        else:
            if ch in ("'", '"'):
                in_str = ch
                out.append(ch)
            elif ch == ";":
                break
            else:
                out.append(ch)
    return "".join(out).strip()


def split_args(s: str) -> List[str]:
    args: List[str] = []
    cur: List[str] = []
    in_str = None
    for ch in s:
        if in_str:
            cur.append(ch)
            if ch == in_str:
                in_str = None
        else:
            if ch in ("'", '"'):
                in_str = ch
                cur.append(ch)
            elif ch == ",":
                args.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        args.append(tail)
    return args


def eval_expr(expr: str, syms: Dict[str, int], pc: int, allow_undef: bool) -> int:
    expr = expr.strip()
    if expr == "$":
        return pc
    if len(expr) == 3 and expr[0] == "'" and expr[2] == "'":
        return ord(expr[1])

    # Handle simple +/- arithmetic
    tokens = re.split(r"([+-])", expr)
    if len(tokens) > 1 and all(t.strip() != "" for t in tokens if t not in ("+", "-")):
        acc = 0
        sign = 1
        idx = 0
        if tokens[0].strip() == "":
            idx = 1
        while idx < len(tokens):
            tok = tokens[idx].strip()
            if tok == "+":
                sign = 1
            elif tok == "-":
                sign = -1
            elif tok:
                acc += sign * eval_expr(tok, syms, pc, allow_undef)
            idx += 1
        return acc

    u = expr.upper()
    if u.startswith("0X"):
        return int(u[2:], 16)
    if u.startswith("$") and len(u) > 1:
        return int(u[1:], 16)
    if u.endswith("H") and len(u) > 1 and u[0].isdigit():
        return int(u[:-1], 16)
    if u.isdigit():
        return int(u, 10)
    if u in syms:
        return syms[u]
    if allow_undef:
        return 0
    raise ValueError(f"Undefined symbol: {expr}")


def assemble_instruction(
    op: str, args: List[str], syms: Dict[str, int], pc: int, pass_num: int
) -> List[int]:
    allow_undef = pass_num == 1
    op = op.upper()

    if op == "DB":
        out: List[int] = []
        for a in args:
            a = a.strip()
            if len(a) >= 2 and ((a[0] == '"' and a[-1] == '"') or (a[0] == "'" and a[-1] == "'")):
                out.extend(a[1:-1].encode("ascii"))
            else:
                out.append(eval_expr(a, syms, pc, allow_undef) & 0xFF)
        return out

    if op == "DW":
        out = []
        for a in args:
            v = eval_expr(a, syms, pc, allow_undef) & 0xFFFF
            out.extend([v & 0xFF, (v >> 8) & 0xFF])
        return out

    if op == "NOP":
        return [0x00]
    if op == "HALT":
        return [0x76]
    if op == "DI":
        return [0xF3]
    if op == "EI":
        return [0xFB]
    if op == "SCF":
        return [0x37]
    if op == "CCF":
        return [0x3F]
    if op == "CPL":
        return [0x2F]
    if op == "RLCA":
        return [0x07]
    if op == "RRCA":
        return [0x0F]
    if op == "RLA":
        return [0x17]
    if op == "RRA":
        return [0x1F]
    if op == "EXX":
        return [0xD9]
    if op == "LDIR":
        return [0xED, 0xB0]
    if op == "NEG":
        return [0xED, 0x44]

    if op == "RET":
        if not args:
            return [0xC9]
        cc = CONDS[args[0].upper()]
        return [0xC0 | (cc << 3)]

    if op == "EX":
        a0, a1 = args[0].upper(), args[1].upper()
        if a0 == "DE" and a1 == "HL":
            return [0xEB]
        if a0 == "AF" and a1 == "AF'":
            return [0x08]
        if a0 == "(SP)" and a1 == "HL":
            return [0xE3]
        raise ValueError(f"Unsupported EX {args}")

    if op == "PUSH":
        return [0xC5 | (RP16_AF[args[0].upper()] << 4)]
    if op == "POP":
        return [0xC1 | (RP16_AF[args[0].upper()] << 4)]

    if op == "INC":
        a0 = args[0].upper()
        if a0 in RP16:
            return [0x03 | (RP16[a0] << 4)]
        return [0x04 | (REGS8[a0] << 3)]

    if op == "DEC":
        a0 = args[0].upper()
        if a0 in RP16:
            return [0x0B | (RP16[a0] << 4)]
        return [0x05 | (REGS8[a0] << 3)]

    if op == "JP":
        if len(args) == 1:
            if args[0].upper() == "(HL)":
                return [0xE9]
            v = eval_expr(args[0], syms, pc, allow_undef) & 0xFFFF
            return [0xC3, v & 0xFF, (v >> 8) & 0xFF]
        cc = CONDS[args[0].upper()]
        v = eval_expr(args[1], syms, pc, allow_undef) & 0xFFFF
        return [0xC2 | (cc << 3), v & 0xFF, (v >> 8) & 0xFF]

    if op == "JR":
        if len(args) == 1:
            target = eval_expr(args[0], syms, pc, allow_undef)
            off = 0 if allow_undef else target - (pc + 2)
            if not (-128 <= off <= 127):
                raise ValueError(f"JR offset out of range ({off}) at 0x{pc:04X} -> {args[0]}")
            return [0x18, off & 0xFF]
        opcode = JR_CONDS[args[0].upper()]
        target = eval_expr(args[1], syms, pc, allow_undef)
        off = 0 if allow_undef else target - (pc + 2)
        if not (-128 <= off <= 127):
            raise ValueError(f"JR cc offset out of range ({off}) at 0x{pc:04X} -> {args[1]}")
        return [opcode, off & 0xFF]

    if op == "DJNZ":
        target = eval_expr(args[0], syms, pc, allow_undef)
        off = 0 if allow_undef else target - (pc + 2)
        if not (-128 <= off <= 127):
            raise ValueError(f"DJNZ offset out of range ({off})")
        return [0x10, off & 0xFF]

    if op == "CALL":
        if len(args) == 1:
            v = eval_expr(args[0], syms, pc, allow_undef) & 0xFFFF
            return [0xCD, v & 0xFF, (v >> 8) & 0xFF]
        cc = CONDS[args[0].upper()]
        v = eval_expr(args[1], syms, pc, allow_undef) & 0xFFFF
        return [0xC4 | (cc << 3), v & 0xFF, (v >> 8) & 0xFF]

    if op == "IN":
        a0, a1 = args[0].upper(), args[1].strip()
        if a0 == "A" and a1.startswith("(") and a1.endswith(")"):
            port = eval_expr(a1[1:-1], syms, pc, allow_undef) & 0xFF
            return [0xDB, port]
        raise ValueError(f"Unsupported IN {args}")

    if op == "OUT":
        a0, a1 = args[0].strip(), args[1].upper()
        if a1 == "A" and a0.startswith("(") and a0.endswith(")"):
            port = eval_expr(a0[1:-1], syms, pc, allow_undef) & 0xFF
            return [0xD3, port]
        raise ValueError(f"Unsupported OUT {args}")

    if op in ("BIT", "RES", "SET"):
        bit = eval_expr(args[0], syms, pc, allow_undef) & 7
        reg = REGS8[args[1].upper()]
        base = {"BIT": 0x40, "RES": 0x80, "SET": 0xC0}[op]
        return [0xCB, base | (bit << 3) | reg]

    if op == "SRL":
        return [0xCB, 0x38 | REGS8[args[0].upper()]]

    if op in ALU_OPS:
        if op == "ADD" and len(args) == 2 and args[0].upper() == "HL":
            return [0x09 | (RP16[args[1].upper()] << 4)]
        if op == "SBC" and len(args) == 2 and args[0].upper() == "HL":
            return [0xED, 0x42 | (RP16[args[1].upper()] << 4)]
        src = args[1] if (len(args) == 2 and args[0].upper() == "A") else args[0]
        su = src.upper()
        alu = ALU_OPS[op]
        if su in REGS8:
            return [0x80 | (alu << 3) | REGS8[su]]
        v = eval_expr(src, syms, pc, allow_undef) & 0xFF
        return [0xC6 | (alu << 3), v]

    if op == "LD":
        dst, src = args[0].strip(), args[1].strip()
        du, su = dst.upper(), src.upper()
        if du in REGS8 and su in REGS8:
            if du == "(HL)" and su == "(HL)":
                raise ValueError("LD (HL), (HL) is HALT")
            return [0x40 | (REGS8[du] << 3) | REGS8[su]]
        if du == "A" and su == "(BC)":
            return [0x0A]
        if du == "A" and su == "(DE)":
            return [0x1A]
        if du == "(BC)" and su == "A":
            return [0x02]
        if du == "(DE)" and su == "A":
            return [0x12]
        if du == "A" and su.startswith("(") and su.endswith(")"):
            addr = eval_expr(src[1:-1], syms, pc, allow_undef) & 0xFFFF
            return [0x3A, addr & 0xFF, (addr >> 8) & 0xFF]
        if su == "A" and du.startswith("(") and du.endswith(")"):
            addr = eval_expr(dst[1:-1], syms, pc, allow_undef) & 0xFFFF
            return [0x32, addr & 0xFF, (addr >> 8) & 0xFF]
        if du == "HL" and su.startswith("(") and su.endswith(")"):
            addr = eval_expr(src[1:-1], syms, pc, allow_undef) & 0xFFFF
            return [0x2A, addr & 0xFF, (addr >> 8) & 0xFF]
        if su == "HL" and du.startswith("(") and du.endswith(")"):
            addr = eval_expr(dst[1:-1], syms, pc, allow_undef) & 0xFFFF
            return [0x22, addr & 0xFF, (addr >> 8) & 0xFF]
        if du == "SP" and su == "HL":
            return [0xF9]
        if du in RP16:
            v = eval_expr(src, syms, pc, allow_undef) & 0xFFFF
            return [0x01 | (RP16[du] << 4), v & 0xFF, (v >> 8) & 0xFF]
        if du in REGS8:
            v = eval_expr(src, syms, pc, allow_undef) & 0xFF
            return [0x06 | (REGS8[du] << 3), v]
        raise ValueError(f"Unsupported LD {dst}, {src}")

    raise ValueError(f"Unsupported mnemonic: {op} {args}")


def assemble_source(src_text: str) -> Tuple[int, bytes, Dict[str, int]]:
    lines = src_text.splitlines()
    syms: Dict[str, int] = {}
    origin = 0x0100

    for pass_num in (1, 2):
        pc = origin
        out = bytearray()
        for lineno, raw in enumerate(lines, 1):
            line = strip_comment(raw)
            if not line:
                continue

            # Check EQU: NAME EQU EXPR
            m_equ = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s+EQU\s+(.+)$", line, re.IGNORECASE)
            if m_equ:
                name = m_equ.group(1).upper()
                syms[name] = eval_expr(m_equ.group(2), syms, pc, pass_num == 1)
                continue

            # Check label: LABEL: [rest]
            if ":" in line:
                # Only treat ':' outside quotes as label delimiter
                in_q = None
                colon_idx = -1
                for idx, ch in enumerate(line):
                    if in_q:
                        if ch == in_q:
                            in_q = None
                    elif ch in ("'", '"'):
                        in_q = ch
                    elif ch == ":":
                        colon_idx = idx
                        break
                if colon_idx != -1:
                    lbl = line[:colon_idx].strip().upper()
                    syms[lbl] = pc
                    line = line[colon_idx + 1 :].strip()
                    if not line:
                        continue

            parts = line.split(None, 1)
            op = parts[0].upper()
            arg_str = parts[1].strip() if len(parts) > 1 else ""

            if op == "ORG":
                origin = eval_expr(arg_str, syms, pc, pass_num == 1)
                pc = origin
                continue

            args = split_args(arg_str) if arg_str else []
            try:
                encoded = assemble_instruction(op, args, syms, pc, pass_num)
            except Exception as exc:
                raise ValueError(f"Line {lineno}: {raw!r} -> {exc}") from exc

            pc += len(encoded)
            if pass_num == 2:
                out.extend(encoded)

    return origin, bytes(out), syms


def main(argv: List[str]) -> int:
    if len(argv) == 4 and argv[1] == "--build-all":
        asm_dir, out_dir = argv[2], argv[3]
        os.makedirs(out_dir, exist_ok=True)
        built = 0
        for fname in sorted(os.listdir(asm_dir)):
            if not fname.endswith(".asm"):
                continue
            src_path = os.path.join(asm_dir, fname)
            com_name = os.path.splitext(fname)[0].upper() + ".COM"
            out_path = os.path.join(out_dir, com_name)
            with open(src_path, "r", encoding="utf-8") as f:
                _, blob, _ = assemble_source(f.read())
            with open(out_path, "wb") as f:
                f.write(blob)
            print(f"ASM  {fname:<14} -> {com_name:<12} ({len(blob):4d} bytes @ 0x0100)")
            built += 1
        print(f"Assembled {built} CP/M .COM binaries onto Drive A: ({out_dir})")
        return 0

    if len(argv) == 3:
        with open(argv[1], "r", encoding="utf-8") as f:
            _, blob, _ = assemble_source(f.read())
        with open(argv[2], "wb") as f:
            f.write(blob)
        return 0

    print("Usage: z80asm.py <input.asm> <output.COM> | z80asm.py --build-all <asm_dir> <disk_a_dir>")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
