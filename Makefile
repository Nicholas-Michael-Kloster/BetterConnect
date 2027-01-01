CC      := gcc
CFLAGS  := -std=c99 -O2 -Wall -Wextra -Werror -pedantic
BIN     := bin/cpm-kernel
SRCS    := c_src/z80.c c_src/cpm_bios.c c_src/cpm_main.c
HDRS    := c_src/z80.h c_src/cpm_bios.h
ASMS    := $(wildcard asm/*.asm)
COMS    := $(patsubst asm/%.asm,disk_a/%.COM,$(ASMS))

.PHONY: all clean test coms install

all: $(BIN) coms

install: all
	bash ./install.sh

$(BIN): $(SRCS) $(HDRS)
	@mkdir -p bin
	$(CC) $(CFLAGS) $(SRCS) -o $(BIN)

coms:
	@mkdir -p disk_a
	python3 asm/z80asm.py --build-all asm disk_a

test: all
	python3 -m unittest discover -s tests -v

clean:
	rm -f $(BIN) disk_a/*.COM
