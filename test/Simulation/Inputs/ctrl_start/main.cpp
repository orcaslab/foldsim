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

// foldsim_ctrl's STATUS.BUSY across a start, against a target whose outputs
// lag its inputs: a folded target may take the control tokens of cycle t + L
// before it gives the outputs (busy) of cycle t. The model target is busy in
// a DCR request's cycle and for RUN cycles from a start's, idle otherwise, so
// a DCR write g cycles before a start leaves g - 1 idle cycles between them.
// The host queues a DCR write, then the start g cycles later, and reads STATUS
// back to back: it must never read idle while the started kernel runs
// ("busy covers everything queued or in flight"). Swept over L and g.

#include <cstdint>
#include <cstdio>
#include <deque>
#include <memory>

#include <foldsim_regs.h>

#include "Vfoldsim_ctrl.h"
#include "verilated.h"

namespace {

constexpr int kPace = 6;     // host cycles per target cycle
constexpr int kRun = 40;     // target cycles a started kernel is busy

std::unique_ptr<Vfoldsim_ctrl> dut;

// ---- The model target ----
struct Out { uint64_t cycle; bool busy; };
int lag = 0;
uint64_t cycles = 0;          // target cycles whose control tokens it took
int run_left = 0;
int pace = 0;
std::deque<Out> outs;         // outputs not yet taken by the endpoint
bool taken[3] = {false, false, false};
uint64_t dcr_cycle = ~0ull, start_cycle = ~0ull;

// Before the clock edge: the model's valid and ready from the endpoint's
// current outputs; the handshakes happen at the edge.
void model_drive() {
  const bool all = dut->reset_valid && dut->dcr_req_valid_valid && dut->dcr_req_rw_valid
                && dut->dcr_req_addr_valid && dut->dcr_req_data_valid && dut->start_valid
                && (dut->mem_reset_valid & 1);
  // Takes a cycle's control tokens every kPace host cycles, and runs at most
  // `lag` cycles ahead of the outputs the endpoint has taken.
  const bool take = all && pace == 0 && outs.size() <= size_t(lag);
  const uint8_t r = take ? 1 : 0;
  dut->reset_ready = r; dut->dcr_req_valid_ready = r; dut->dcr_req_rw_ready = r;
  dut->dcr_req_addr_ready = r; dut->dcr_req_data_ready = r; dut->start_ready = r;
  dut->mem_reset_ready = r;
  // The oldest output, once the cycles `lag` past it have been taken.
  const bool give = !outs.empty() && cycles >= outs.front().cycle + 1 + uint64_t(lag);
  dut->dcr_rsp_valid_valid = give && !taken[0];
  dut->dcr_rsp_data_valid = give && !taken[1];
  dut->busy_valid = give && !taken[2];
  dut->dcr_rsp_valid_bits = 0;
  dut->dcr_rsp_data_bits = 0;
  dut->busy_bits = give && outs.front().busy;
}

void model_edge() {
  const bool take = dut->start_ready;
  if (dut->dcr_rsp_valid_valid && dut->dcr_rsp_valid_ready) taken[0] = true;
  if (dut->dcr_rsp_data_valid && dut->dcr_rsp_data_ready) taken[1] = true;
  if (dut->busy_valid && dut->busy_ready) taken[2] = true;
  if (taken[0] && taken[1] && taken[2]) {
    outs.pop_front();
    taken[0] = taken[1] = taken[2] = false;
  }
  pace = (pace == 0) ? (take ? kPace - 1 : 0) : pace - 1;
  if (take) {
    const bool rst = dut->reset_bits, dcr = dut->dcr_req_valid_bits, start = dut->start_bits;
    if (dcr) dcr_cycle = cycles;
    if (start) start_cycle = cycles;
    outs.push_back({cycles, !rst && (dcr || start || run_left > 0)});
    run_left = rst ? 0 : start ? kRun : (run_left > 0 ? run_left - 1 : 0);
    ++cycles;
  }
}

void tick() {
  dut->clk = 0;
  model_drive();
  dut->eval();
  model_drive();
  dut->eval();
  model_edge();
  dut->clk = 1;
  dut->eval();
}

void reg_write(uint32_t addr, uint32_t data) {
  dut->s_awvalid = 1; dut->s_awaddr = addr; dut->s_wvalid = 1; dut->s_wdata = data; dut->s_bready = 1;
  for (int i = 0; i < 16 && (dut->s_awvalid || dut->s_wvalid); ++i) {
    dut->clk = 0; model_drive(); dut->eval();
    const bool aw = dut->s_awready, w = dut->s_wready;
    tick();
    if (aw) dut->s_awvalid = 0;
    if (w) dut->s_wvalid = 0;
  }
  for (int i = 0; i < 16 && !dut->s_bvalid; ++i) tick();
  tick();
  dut->s_bready = 0;
}

uint32_t reg_read(uint32_t addr) {
  dut->s_arvalid = 1; dut->s_araddr = addr;
  for (int i = 0; i < 16 && dut->s_arvalid; ++i) {
    dut->clk = 0; model_drive(); dut->eval();
    const bool ar = dut->s_arready;
    tick();
    if (ar) dut->s_arvalid = 0;
  }
  for (int i = 0; i < 16 && !dut->s_rvalid; ++i) tick();
  const uint32_t data = dut->s_rdata;
  dut->s_rready = 1;
  tick();
  dut->s_rready = 0;
  return data;
}

void command(uint32_t op, uint32_t addr, uint32_t data) {
  reg_write(FOLDSIM_REG_CMD_ADDR, addr);
  reg_write(FOLDSIM_REG_CMD_DATA, data);
  reg_write(FOLDSIM_REG_CMD, op);
}

// One case: returns the number of STATUS reads that saw idle while the kernel ran.
int run_case(int l, int gap) {
  lag = l; cycles = 0; run_left = 0; pace = 0; outs.clear();
  taken[0] = taken[1] = taken[2] = false; dcr_cycle = start_cycle = ~0ull;
  dut->mem_idle = 1;
  dut->reset = 1;
  for (int i = 0; i < 8; ++i) tick();
  dut->reset = 0;
  for (int i = 0; reg_read(FOLDSIM_REG_STATUS) & FOLDSIM_STATUS_BUSY; ++i)
    if (i > 100000) { printf("  lag %d gap %d: busy after the reset\n", l, gap); return 1; }
  command(FOLDSIM_CMD_DCR_WRITE, 0x5, 0);
  for (int i = 0; dcr_cycle == ~0ull; ++i)
    if (tick(), i > 100000) { printf("  lag %d gap %d: the write never ran\n", l, gap); return 1; }
  // Queue the start so that it lands `gap` target cycles after the write.
  while (cycles + 1 < dcr_cycle + uint64_t(gap)) tick();
  command(FOLDSIM_CMD_START, 0, 0);
  int bad = 0;
  for (;;) {
    const uint32_t s = reg_read(FOLDSIM_REG_STATUS);
    const bool started = start_cycle != ~0ull;
    const bool running = !started || run_left > 0 || cycles <= start_cycle + kRun + uint64_t(l) + 1;
    if (!(s & FOLDSIM_STATUS_BUSY)) {
      if (running) ++bad;
      else break;
    }
    if (cycles > 100000) { printf("  lag %d gap %d: never idle\n", l, gap); return bad + 1; }
  }
  printf("  lag %d gap %d (write at %lu, start at %lu): %s (%d idle reads while running)\n", l, gap,
         (unsigned long)dcr_cycle, (unsigned long)start_cycle, bad ? "IDLE DURING THE KERNEL" : "ok", bad);
  return bad;
}

}  // namespace

int main(int argc, char** argv) {
  Verilated::commandArgs(argc, argv);
  dut = std::make_unique<Vfoldsim_ctrl>();
  int failures = 0;
  for (int l = 0; l <= 4; ++l)
    for (int gap = 1; gap <= 6; ++gap)
      failures += run_case(l, gap) ? 1 : 0;
  dut->final();
  dut.reset();
  if (failures) {
    printf("FAILED: %d case(s)\n", failures);
    return 1;
  }
  printf("PASSED!\n");
  return 0;
}
