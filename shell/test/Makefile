# The shell's unit tests in Verilator: the memory endpoint (rtl/foldsim_mem.sv)
# against the normative bank model (model/dram_bank_model.h), once per endpoint
# configuration; and the kernel's fixed engines (foldsim_afu FOLDSIM_VENGINES,
# run-vmem_engine): rtl/foldsim_vmem_engine.sv linted at the kernel's parameters
# (-Wall, warnings fatal), then two of them on one foldsim_vmem_share as the
# kernel binds them (foldsim_vmem_engine/tb.sv), against a step-ordered
# reference, a few memory latencies and stalls; and the virtual-memory port's
# region base (run-vport).
#
#   make [VERILATOR=<verilator>] [BUILD_DIR=<dir>] [-j]   build and run them all
#   make run-<variant>                                     one of them
#
# A variant is the endpoint's parameters and the test's matching defines.

SHELL_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/..)
RTL_DIR := $(SHELL_DIR)/rtl
TEST_DIR := $(SHELL_DIR)/test/foldsim_mem
VERILATOR ?= verilator
BUILD_DIR ?= $(CURDIR)/build
THREADS ?= $(shell python3 -c 'import multiprocessing as mp; print(min(16, mp.cpu_count()))')

VARIANTS := base staged spec spec2 s8 spec_s8 spec2_s8 ch2

PARAMS_base :=
PARAMS_staged := -GSTAGED=1
PARAMS_spec := -GSTAGED=1 -GSPEC=1
PARAMS_spec2 := -GSTAGED=1 -GSPEC=2
PARAMS_s8 := -GSTAGED=1 -GSLOTS=8
PARAMS_spec_s8 := -GSTAGED=1 -GSLOTS=8 -GSPEC=1
PARAMS_spec2_s8 := -GSTAGED=1 -GSLOTS=8 -GSPEC=2
PARAMS_ch2 := -GSTAGED=1 -GCH_SHIFT=1

DEFS_base :=
DEFS_staged :=
DEFS_spec := -DFOLDSIM_MEM_SPEC=1
DEFS_spec2 := -DFOLDSIM_MEM_SPEC=2
DEFS_s8 := -DFOLDSIM_MEM_READ_SLOTS=8
DEFS_spec_s8 := -DFOLDSIM_MEM_READ_SLOTS=8 -DFOLDSIM_MEM_SPEC=1
DEFS_spec2_s8 := -DFOLDSIM_MEM_READ_SLOTS=8 -DFOLDSIM_MEM_SPEC=2
DEFS_ch2 := -DFOLDSIM_MEM_CH_SHIFT=1

CXXFLAGS := -std=c++17 -Wall -Wextra -Wfatal-errors -Werror -fPIC -O2 -DNDEBUG -I$(TEST_DIR) -I$(SHELL_DIR)/model
VL_FLAGS := --exe --language 1800-2012 --assert -Wall -Wpedantic \
            -Wno-DECLFILENAME -Wno-REDEFMACRO -Wno-GENUNNAMED \
            --x-initial unique --x-assign unique -DSIMULATION -DNDEBUG -j $(THREADS) \
            -I$(RTL_DIR) $(RTL_DIR)/foldsim_token.sv --cc foldsim_mem --top-module foldsim_mem
RTL_SRCS := $(wildcard $(RTL_DIR)/*.sv $(RTL_DIR)/*.vh)

# run-<variant> is never a file, so it always runs (make applies no pattern
# rule to a phony target).
.PHONY: all build clean

all: $(addprefix run-,$(VARIANTS))
build: $(foreach v,$(VARIANTS),$(BUILD_DIR)/$(v)/foldsim_mem)

# verilator --build runs its own make, which cannot reach this make's
# jobserver, so it gets a clean MAKEFLAGS.
$(BUILD_DIR)/%/foldsim_mem: $(TEST_DIR)/main.cpp $(SHELL_DIR)/model/dram_bank_model.h $(SHELL_DIR)/model/dram_timing.h $(RTL_SRCS)
	@mkdir -p $(@D)
	MAKEFLAGS= $(VERILATOR) --build $(VL_FLAGS) $(PARAMS_$*) $(TEST_DIR)/main.cpp \
		-CFLAGS '$(CXXFLAGS) $(DEFS_$*)' --Mdir $(@D)/obj_dir -o ../foldsim_mem

run-%: $(BUILD_DIR)/%/foldsim_mem
	$<

ENGINE_DIR := $(SHELL_DIR)/test/foldsim_vmem_engine
ENGINE_LINT := --lint-only -Wall -Wpedantic -Wno-DECLFILENAME -Wno-GENUNNAMED -GD=4096 -GL=1024 \
               --top-module foldsim_vmem_engine $(RTL_DIR)/foldsim_vmem_engine.sv
all: run-vmem_engine
build: $(BUILD_DIR)/vmem_engine/Vtb
$(BUILD_DIR)/vmem_engine/Vtb: $(ENGINE_DIR)/tb.sv $(RTL_DIR)/foldsim_vmem_engine.sv $(RTL_DIR)/foldsim_vmem_share.sv
	@mkdir -p $(@D)
	$(VERILATOR) $(ENGINE_LINT) -GFENCE=0 -GBW=6
	$(VERILATOR) $(ENGINE_LINT) -GFENCE=3059 -GBW=20
	MAKEFLAGS= $(VERILATOR) --binary --timing --assert -O2 -Wno-fatal -Wno-lint -Wno-style -DSIMULATION -j $(THREADS) \
		--top-module tb --Mdir $(@D)/obj_dir -o ../Vtb $(ENGINE_DIR)/tb.sv \
		$(RTL_DIR)/foldsim_vmem_engine.sv $(RTL_DIR)/foldsim_vmem_share.sv

.PHONY: run-vmem_engine
run-vmem_engine: $(BUILD_DIR)/vmem_engine/Vtb
	$< +seed=1
	$< +seed=2 +lmax=5 +stall=0
	$< +seed=3 +lmax=900 +stall=40

# The virtual-memory port's region base (rtl/foldsim_vport.sv) as the runtime
# places it: VMEM_BASE_LO (a move), the host's clear, then VMEM_BASE_HI; and a
# move with writes queued, drained to the old region (foldsim_vport/tb.sv).
VPORT_DIR := $(SHELL_DIR)/test/foldsim_vport
all: run-vport
build: $(BUILD_DIR)/vport/Vtb
$(BUILD_DIR)/vport/Vtb: $(VPORT_DIR)/tb.sv $(RTL_DIR)/foldsim_vport.sv
	@mkdir -p $(@D)
	$(VERILATOR) --lint-only -Wall -Wno-DECLFILENAME -Wno-GENUNNAMED --top-module foldsim_vport $(RTL_DIR)/foldsim_vport.sv
	MAKEFLAGS= $(VERILATOR) --binary --timing --assert -O1 -Wno-fatal -Wno-lint -Wno-style -DSIMULATION -j $(THREADS) \
		--top-module tb --Mdir $(@D)/obj_dir -o ../Vtb $(VPORT_DIR)/tb.sv $(RTL_DIR)/foldsim_vport.sv

.PHONY: run-vport
run-vport: $(BUILD_DIR)/vport/Vtb
	$<

# The folded memory ports' registered boundary (rtl/foldsim_mem_fold.sv's REQ
# input register and slots, its RSP pushed to rtl/foldsim_mem_xrsp.sv) against
# the unfolded reference (rtl/foldsim_mem_par.sv) on the same per-port token
# traffic from causal simulator models, per-port ready and changing offers
# (foldsim_mem_xstage/tb.sv): RSP records and bank statistics identical, no
# error. Needs the endpoint threaded PORTS ways (portfold_gen.sh, a frozen
# snapshot with these parameters), so it is not part of `all`:
#   make run-mem_xstage THREADED=<snapshot dir> [PORTS=16 ID_W=8 CH_SHIFT=4]
XSTAGE_DIR := $(SHELL_DIR)/test/foldsim_mem_xstage
PORTS ?= 16
ID_W ?= 8
CH_SHIFT ?= 4
XSTAGE_RUNS := "+n=200 +mode=random +late=0" "+n=200 +mode=random +late=1" "+n=200 +mode=one +late=0 +gap=0 +flip=0" \
               "+n=200 +mode=all +late=0 +gap=0 +flip=2" "+n=200 +mode=rows +late=0" \
               "+n=200 +mode=random +late=0 +gap=70 +flip=5 +lat=100" "+n=200 +mode=random +late=1 +refresh=pb"
$(BUILD_DIR)/mem_xstage/Vtb: $(XSTAGE_DIR)/tb.sv $(RTL_SRCS)
	@test -s "$(THREADED)/foldsim_mem_threaded.sv" || { echo "run-mem_xstage: THREADED=<portfold_gen.sh snapshot dir>"; exit 1; }
	@mkdir -p $(@D)
	$(VERILATOR) --lint-only -Wall -Wno-DECLFILENAME -Wno-GENUNNAMED --top-module foldsim_mem_xrsp $(RTL_DIR)/foldsim_mem_xrsp.sv
	MAKEFLAGS= $(VERILATOR) --binary --timing -O2 -Wno-fatal -Wno-lint -Wno-style -j $(THREADS) -I$(RTL_DIR) \
		+define+TB_PORTS=$(PORTS) +define+TB_ID_W=$(ID_W) +define+TB_CH_SHIFT=$(CH_SHIFT) \
		--top-module tb --Mdir $(@D)/obj_dir -o ../Vtb $(RTL_DIR)/foldsim_token.sv $(RTL_DIR)/foldsim_mem_bmap.sv \
		$(RTL_DIR)/foldsim_mem_bank.sv $(RTL_DIR)/foldsim_mem.sv $(RTL_DIR)/foldsim_mem_par.sv \
		$(RTL_DIR)/foldsim_mem_fold.sv $(RTL_DIR)/foldsim_mem_xrsp.sv $(THREADED)/foldsim_mem_threaded.sv $(XSTAGE_DIR)/tb.sv

.PHONY: run-mem_xstage
run-mem_xstage: $(BUILD_DIR)/mem_xstage/Vtb
	@for a in $(XSTAGE_RUNS); do r=$$($< +verilator+rand+reset+2 $$a | grep -E 'PASS|FAIL|MISMATCH|TIMEOUT|ERROR'); \
		echo "[$$a] $$r"; echo "$$r" | grep -q '^PASS' || exit 1; done

clean:
	rm -rf $(BUILD_DIR)
