# Simple Synth 
#
# Needs:   make, a C compiler (gcc/clang), git
# Windows: run from an MSYS2 / MinGW shell.
#
#   make             build the plugin into build/
#   make lib         build src/synth.c as a shared library (build/libsynth.*)
#   make render      render test/test.mid with it to build/render.wav
#                    (MIDI=other.mid to use another file; needs Python 3)
#   make install     copy the plugin to the per-user CLAP folder
#   make clean       remove build/

NAME     := SimpleSynth
LIBNAME  := libsynth
SRC_DIR  := src
SRC      := $(wildcard $(SRC_DIR)/*.c)
HDR      := $(wildcard $(SRC_DIR)/*.h)
BUILD    := build
DEPS     := deps

CFLAGS   ?= -O2 -std=c11 -Wall -Wextra
CFLAGS   += -I$(SRC_DIR)

ifeq ($(OS),Windows_NT)
  PLATFORM := windows
else ifeq ($(shell uname -s),Darwin)
  PLATFORM := mac
else
  PLATFORM := linux
endif

ifeq ($(PLATFORM),linux)
  CC       ?= gcc
  CFLAGS   += -fPIC -fvisibility=hidden
  LDFLAGS  += -shared
  LDLIBS   += -lm
  INSTALL_DIR := $(HOME)/.clap
  EXE      :=
endif

ifeq ($(PLATFORM),mac)
  CC       := clang
  CFLAGS   += -fPIC -fvisibility=hidden
  LDFLAGS  += -bundle
  EXE      :=
endif

ifeq ($(PLATFORM),windows)
  CC       := gcc
  LDFLAGS  += -shared -static-libgcc
  EXE      := .exe
endif

# Test library: src/synth.c built directly as a shared library so that
# test/render_midi.py can call the synth through ctypes (no wrapper code).
TESTLIB_CFLAGS := -O0 -std=c11 -Wall -Wextra -I$(SRC_DIR)
ifeq ($(PLATFORM),linux)
  TESTLIB       := $(BUILD)/$(LIBNAME).so
  TESTLIB_FLAGS := -shared -fPIC
  PYTHON        ?= python3
endif
ifeq ($(PLATFORM),mac)
  TESTLIB       := $(BUILD)/$(LIBNAME).dylib
  TESTLIB_FLAGS := -dynamiclib -fPIC
  PYTHON        ?= python3
endif
ifeq ($(PLATFORM),windows)
  TESTLIB       := $(BUILD)/$(LIBNAME).dll
  TESTLIB_FLAGS := -shared
  PYTHON        ?= python
endif
MIDI ?= test/test.mid

.PHONY: all lib render clean 

all: $(TESTLIB)

$(TESTLIB): $(SRC_DIR)/synth.c $(SRC_DIR)/synth.h
	mkdir -p $(BUILD)
	$(CC) $(TESTLIB_CFLAGS) $(TESTLIB_FLAGS) $(SRC_DIR)/synth.c -lm -o $(TESTLIB)

lib: $(TESTLIB)

render: $(TESTLIB)
	$(PYTHON) test/render_midi.py $(MIDI) --lib $(TESTLIB)

clean:
	rm -rf $(BUILD)
