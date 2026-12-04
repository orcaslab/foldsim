// Copyright © 2019-2023
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// FoldScout's configuration registers end to end: a host on the kernel
// (foldsim_emul: the kernel's top, the shell and a FoldScout simulator in
// Verilator), as a runtime would drive it through the control port. Built by
// test/Simulation/shell-config.test with the emulator; the target is
// test/Simulation/Inputs/cfg_kernel/kern.sv (a run of a parameterized design
// with a sum of its outputs, read back by a DCR read).
//
//   foldsim_cfg_host <golden> [--errors] [--keep] [--stall]
//
// <golden>: a configuration a line, `<input>=<value>[,...] <sum>`, the sum a
// run of the RTL built at it gives (tb_kern.sv). For each in turn: hold the
// target, write the values, apply them, run, and compare the sum; with the
// host and target cycles of the run's window, whose ratio is the frame. With
// --errors, then: a value written while the target runs, and values out of
// range (past the most, below the least, a size's value not listed), each
// ignored with ERROR and its cause, the value kept; and the last configuration
// run again after them. (Kern's DCR address 0 is a run's length.)
//
// A kernel with virtual memories (VMEM_BYTES not 0) has its region placed as
// a runtime places it after the kernel's reset: cleared, its base written,
// then VMEM_ZERO. An apply leaves the region not placed and its memory as
// the previous configuration left it (the controllers' dirty rows written
// back): after each, once APPLYING is clear, the region is restored and
// placed again the same way. --keep: never cleared nor said zero (what a
// host that does not restore it gets: the previous configuration's rows).
//
// --stall (a kernel built with FOLDSIM_CFG_UNCHECKED, whose registers take
// any value): the first input that lists values is given one it does not
// list, which the simulator refuses -- it takes no step, so no target cycle
// finishes and the target's reset never ends; with virtual memories their
// region is left unplaced too, so it also waits on memory -- and then,
// through the protocol as ever (hold, write, release), the last
// configuration again, which runs and matches: holding and applying need
// no target cycle.

#include "foldsim_emul.h"
#include "foldsim_regs.h"

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <map>
#include <sstream>
#include <string>
#include <vector>

namespace {

foldsim::foldsim_emul kernel;

uint32_t rd(uint32_t off) {
  uint32_t v = 0;
  if (kernel.reg_read(off, &v) != 0) {
    fprintf(stderr, "read of 0x%x failed\n", off);
    exit(1);
  }
  return v;
}

void wr(uint32_t off, uint32_t v) {
  if (kernel.reg_write(off, v) != 0) {
    fprintf(stderr, "write of 0x%x failed\n", off);
    exit(1);
  }
}

template <typename F> void poll(uint32_t off, F done, const char* what) {
  for (int i = 0; i < 200000; ++i)
    if (done(rd(off)))
      return;
  fprintf(stderr, "TIMEOUT: %s\n", what);
  exit(1);
}

void command(uint32_t op, uint32_t addr, uint32_t data) {
  poll(FOLDSIM_REG_STATUS, [](uint32_t s) { return !(s & FOLDSIM_STATUS_FULL); }, "a command taken");
  wr(FOLDSIM_REG_CMD_ADDR, addr);
  wr(FOLDSIM_REG_CMD_DATA, data);
  wr(FOLDSIM_REG_CMD, op);
}

void wait_idle(const char* what) {
  poll(FOLDSIM_REG_STATUS, [](uint32_t s) { return !(s & FOLDSIM_STATUS_BUSY); }, what);
}

uint32_t dcr_read(uint32_t addr) {
  command(FOLDSIM_CMD_DCR_READ, addr, 0);
  poll(FOLDSIM_REG_STATUS, [](uint32_t s) { return (s & FOLDSIM_STATUS_RSP) != 0; }, "a DCR read answered");
  return rd(FOLDSIM_REG_DCR_RSP);
}

uint64_t counter(uint32_t lo) {
  uint32_t l = rd(lo), h = rd(lo + 4);
  return (uint64_t(h) << 32) | l;
}

struct input_t {
  uint32_t width, kind, min, max, init;
  std::vector<uint32_t> values;
};
std::vector<input_t> inputs;
const char* kKinds[] = {"count", "latency", "chain", "size", "input"};

uint32_t status() { return rd(FOLDSIM_REG_CFG_STATUS); }

uint64_t vmem_bytes = 0;
bool keep = false;
const uint64_t kVmemBase = 0x100000000ull;

// The virtual memories' region restored (zero) and placed.
void place_vmem() {
  if (vmem_bytes == 0)
    return;
  if (!keep) {
    std::vector<uint8_t> zeros(vmem_bytes, 0);
    if (kernel.mem_write(kVmemBase, zeros.data(), zeros.size()) != 0) {
      fprintf(stderr, "the region's clear failed\n");
      exit(1);
    }
  }
  wr(FOLDSIM_REG_VMEM_BASE_LO, uint32_t(kVmemBase));
  wr(FOLDSIM_REG_VMEM_BASE_HI, uint32_t(kVmemBase >> 32));
  if (!keep)
    wr(FOLDSIM_REG_VMEM_ZERO, 1);
  poll(FOLDSIM_REG_STATUS, [](uint32_t s) { return !(s & FOLDSIM_STATUS_VMEM_MOVE); }, "the region placed");
}

void hold() {
  wr(FOLDSIM_REG_CFG_CTRL, FOLDSIM_CFG_CTRL_HOLD);
  poll(FOLDSIM_REG_CFG_STATUS, [](uint32_t s) { return (s & FOLDSIM_CFG_STATUS_HELD) != 0; }, "the target held");
}

void release() {
  wr(FOLDSIM_REG_CFG_CTRL, 0);
  poll(FOLDSIM_REG_CFG_STATUS, [](uint32_t s) { return !(s & FOLDSIM_CFG_STATUS_APPLYING); }, "the values applied");
  place_vmem();
  wait_idle("finished its reset");
}

// One run of the target: its sum, and the frame over the run's window.
uint32_t run(double* frame) {
  const uint64_t t0 = counter(FOLDSIM_REG_TCYCLES_LO), h0 = counter(FOLDSIM_REG_HCYCLES_LO);
  command(FOLDSIM_CMD_START, 0, 0);
  wait_idle("finished its run");
  const uint64_t t1 = counter(FOLDSIM_REG_TCYCLES_LO), h1 = counter(FOLDSIM_REG_HCYCLES_LO);
  *frame = double(h1 - h0) / double(t1 - t0);
  return dcr_read(0);
}

// A value written: what the block made of it, then its error cleared.
void try_value(const char* what, uint32_t i, uint32_t v) {
  wr(FOLDSIM_REG_CFG_VALUE(i), v);
  const uint32_t s = status();
  printf("%s: input %u = %u: %s%s%s, value %u\n", what, i, v, (s & FOLDSIM_CFG_STATUS_ERROR) ? "ERROR" : "no error",
         (s & FOLDSIM_CFG_STATUS_NOT_HELD) ? " NOT_HELD" : "", (s & FOLDSIM_CFG_STATUS_RANGE) ? " RANGE" : "",
         rd(FOLDSIM_REG_CFG_VALUE(i)));
  wr(FOLDSIM_REG_CFG_STATUS, FOLDSIM_CFG_STATUS_ERROR | FOLDSIM_CFG_STATUS_NOT_HELD | FOLDSIM_CFG_STATUS_RANGE);
}

} // namespace

int main(int argc, char** argv) {
  if (argc < 2) {
    fprintf(stderr, "usage: %s <golden> [--errors] [--keep]\n", argv[0]);
    return 2;
  }
  bool errors = false, stall = false;
  for (int i = 2; i < argc; ++i) {
    errors |= !strcmp(argv[i], "--errors");
    keep |= !strcmp(argv[i], "--keep");
    stall |= !strcmp(argv[i], "--stall");
  }
  if (kernel.init() != 0)
    return 1;
  if (rd(FOLDSIM_REG_ID) != FOLDSIM_ID) {
    fprintf(stderr, "not a foldsim kernel\n");
    return 1;
  }
  vmem_bytes = rd(FOLDSIM_REG_VMEM_BYTES) | (uint64_t(rd(FOLDSIM_REG_VMEM_BYTES_HI)) << 32);
  if (vmem_bytes != 0)
    printf("virtual memories: %llu bytes\n", (unsigned long long)vmem_bytes);
  place_vmem();
  wr(FOLDSIM_REG_CTRL, 1);
  wait_idle("finished the kernel's reset");

  // The inputs, from their descriptors.
  const uint32_t info = rd(FOLDSIM_REG_CFG_INFO);
  if (!FOLDSIM_CFG_PRESENT(info)) {
    printf("no configuration registers (0x%08x)\n", info);
    return 1;
  }
  for (uint32_t i = 0; i < FOLDSIM_CFG_INPUTS(info); ++i) {
    const uint32_t d = rd(FOLDSIM_REG_CFG_DESC(i, 0));
    input_t x{FOLDSIM_CFG_DESC_WIDTH(d), FOLDSIM_CFG_DESC_KIND(d), rd(FOLDSIM_REG_CFG_DESC(i, 1)),
              rd(FOLDSIM_REG_CFG_DESC(i, 2)), rd(FOLDSIM_REG_CFG_DESC(i, 3)), {}};
    for (uint32_t k = 0; k < FOLDSIM_CFG_DESC_NVALUES(d); ++k)
      x.values.push_back(rd(FOLDSIM_REG_CFG_LIST(FOLDSIM_CFG_DESC_VOFF(d) + k)));
    printf("input %u: %s, %u bits, %u..%u", i, x.kind < 5 ? kKinds[x.kind] : "?", x.width, x.min, x.max);
    for (size_t k = 0; k < x.values.size(); ++k)
      printf("%s%u", k ? "/" : " (", x.values[k]);
    printf("%s, default %u, value %u\n", x.values.empty() ? "" : ")", x.init, rd(FOLDSIM_REG_CFG_VALUE(i)));
    inputs.push_back(x);
  }

  // The configurations: <index or name>=<value>,... and the RTL's sum. The
  // names are foldsim_sim.json's; the golden gives them in its order, so an
  // input is the n-th name seen.
  std::ifstream golden(argv[1]);
  std::string line;
  std::map<std::string, uint32_t> index;
  int failures = 0;
  uint32_t last_sum = 0;
  std::string last_text;
  std::vector<std::pair<uint32_t, uint32_t>> last_values;
  auto configure = [&](const std::vector<std::pair<uint32_t, uint32_t>>& values) {
    hold();
    for (auto& [i, v] : values)
      wr(FOLDSIM_REG_CFG_VALUE(i), v);
    if (status() & FOLDSIM_CFG_STATUS_ERROR)
      printf("a value refused (status 0x%x)\n", status());
    release();
  };
  auto check = [&](const std::string& text, uint32_t want) {
    double frame = 0;
    const uint32_t sum = run(&frame);
    const bool ok = sum == want;
    failures += !ok;
    printf("%s: %s, sum %08x (RTL %08x), H %.2f\n", text.c_str(), ok ? "MATCH" : "MISMATCH", sum, want, frame);
  };
  while (std::getline(golden, line)) {
    std::istringstream ls(line);
    std::string text, sum;
    // (Other lines, as a Verilator run's report, are passed over.)
    if (!(ls >> text >> sum) || text.find('=') == std::string::npos ||
        sum.find_first_not_of("0123456789abcdefABCDEF") != std::string::npos)
      continue;
    std::vector<std::pair<uint32_t, uint32_t>> values;
    std::istringstream ts(text);
    std::string item;
    while (std::getline(ts, item, ',')) {
      auto eq = item.find('=');
      auto name = item.substr(0, eq);
      if (!index.count(name))
        index.emplace(name, uint32_t(index.size()));
      values.push_back({index[name], uint32_t(strtoul(item.c_str() + eq + 1, nullptr, 0))});
    }
    configure(values);
    last_values = values;
    check(text, uint32_t(strtoul(sum.c_str(), nullptr, 16)));
    last_sum = uint32_t(strtoul(sum.c_str(), nullptr, 16));
    last_text = text;
  }
  printf("applied %u configurations\n", rd(FOLDSIM_REG_CFG_APPLIES));

  for (uint32_t i = 0; stall && i < inputs.size(); ++i) {
    const auto& y = inputs[i];
    uint32_t bad = y.min;
    bool found = false;
    for (uint32_t v = y.min; v < y.max && !y.values.empty() && !found; ++v) {
      bool listed = false;
      for (auto l : y.values)
        listed |= l == v;
      if (!listed) {
        bad = v;
        found = true;
      }
    }
    if (!found)
      continue;
    // The value the simulator refuses, applied: the target takes no step.
    hold();
    wr(FOLDSIM_REG_CFG_VALUE(i), bad);
    printf("refused value: input %u = %u: %s\n", i, bad, (status() & FOLDSIM_CFG_STATUS_ERROR) ? "ERROR" : "taken");
    wr(FOLDSIM_REG_CFG_CTRL, 0);
    poll(FOLDSIM_REG_CFG_STATUS, [](uint32_t s) { return !(s & FOLDSIM_CFG_STATUS_APPLYING); }, "the value applied");
    const uint64_t t0 = counter(FOLDSIM_REG_TCYCLES_LO);
    for (int k = 0; k < 2000; ++k)
      rd(FOLDSIM_REG_STATUS);
    const uint64_t t1 = counter(FOLDSIM_REG_TCYCLES_LO);
    printf("then: %s, target cycles %s\n", (rd(FOLDSIM_REG_STATUS) & FOLDSIM_STATUS_BUSY) ? "busy" : "idle",
           t1 == t0 ? "stopped" : "running");
    // Recovered as any switch is made.
    hold();
    printf("hold: %s, target %s\n", (status() & FOLDSIM_CFG_STATUS_HELD) ? "HELD" : "not held",
           (status() & FOLDSIM_CFG_STATUS_TARGET_HELD) ? "in reset" : "taking no step");
    configure(last_values);
    check(last_text + " after it", last_sum);
    break;
  }

  if (errors && !inputs.empty()) {
    // A value written while the target runs: ignored, NOT_HELD.
    const auto& x = inputs[0];
    const uint32_t other = x.values.empty() ? x.min : x.values.front();
    // (A long run: Kern's DCR address 0 is its length.)
    command(FOLDSIM_CMD_DCR_WRITE, 0, 20000);
    command(FOLDSIM_CMD_START, 0, 0);
    try_value("written while running", 0, other);
    printf("then: STATUS %s\n", (rd(FOLDSIM_REG_STATUS) & FOLDSIM_STATUS_BUSY) ? "busy" : "idle");
    wait_idle("finished its run");
    command(FOLDSIM_CMD_DCR_WRITE, 0, 200);
    // Values out of range, while held: ignored, RANGE.
    hold();
    for (uint32_t i = 0; i < inputs.size(); ++i) {
      const auto& y = inputs[i];
      if (y.max != 0xffffffffu)
        try_value("past the most", i, y.max + 1);
      if (y.min > 0)
        try_value("below the least", i, y.min - 1);
      for (uint32_t v = y.min; v < y.max && !y.values.empty(); ++v) {
        bool listed = false;
        for (auto l : y.values)
          listed |= l == v;
        if (!listed) {
          try_value("not listed", i, v);
          break;
        }
      }
    }
    release();
    // The configuration of before, run again.
    check(last_text + " again", last_sum);
  }
  printf("%s\n", failures ? "FAILED" : "PASSED");
  return failures ? 1 : 0;
}
