// fsim-firrtl.test's harness: the same code drives Verilator's model of
// firtool's SystemVerilog and the model fsim builds from the FIRRTL itself.
// Inputs change after the rising edge and from an output (a from chain) in
// the same cycle; every output is printed after every evaluation. Both
// memories are loaded before the first evaluation and read back at the end
// (fsim: by their paths; Verilator: public by mem_public.vlt).
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#ifdef FSIM
#include "Top_model.h"
typedef TopModel Device;
#else
#include "VTop.h"
#include "VTop___024root.h"
typedef VTop Device;
#endif

// Element i of memory k (0: m, 1: mc), 16 bits.
static uint16_t* element(Device* d, int k, int i) {
#ifdef FSIM
  fsim::Memory m = d->memory(k ? "mc_ext" : "m_ext");
  if (!m || m.depth != 16 || m.bits != 16) {
    fprintf(stderr, "no memory %s\n", k ? "mc_ext" : "m_ext");
    exit(1);
  }
  return reinterpret_cast<uint16_t*>(m.at(i));
#else
  return k ? &d->rootp->Top__DOT__mc_ext__DOT__Memory[i] : &d->rootp->Top__DOT__m_ext__DOT__Memory[i];
#endif
}

static void show(Device* d, int c, const char* when) {
  printf("%d %s q %08x chain %02x rdata %04x cdata %04x cnt %04x w %02x%08x%08x rw %04x\n", c, when,
         unsigned(d->q), unsigned(d->chain), unsigned(d->rdata), unsigned(d->cdata), unsigned(d->cnt),
         unsigned(d->wide_out[2]), unsigned(d->wide_out[1]), unsigned(d->wide_out[0]), unsigned(d->rwdata));
}

int main() {
  Device* d = new Device;
  for (int k = 0; k < 2; ++k)
    for (int i = 0; i < 16; ++i) *element(d, k, i) = uint16_t(0x5a00 + k * 0x100 + i * 7);
  d->reset = 1;
  for (int c = 0; c < 3; ++c) {
    d->clock = 0; d->eval();
    d->clock = 1; d->eval();
  }
  d->reset = 0;
  uint32_t x = 1;
  for (int c = 0; c < 300; ++c) {
    d->clock = 0;
    d->eval();
    show(d, c, "fall");
    // from an output, in the same cycle
    d->a = uint8_t(x >> 3) ^ d->chain;
    if (c % 5 == 2) d->eval();  // an evaluation without a clock change
    show(d, c, "mid");
    d->clock = 1;
    d->eval();
    show(d, c, "rise");
    x = x * 1103515245u + 12345u;
    d->vld = (x >> 20) & 15;
    d->wen = (x >> 9) & 1;
    d->waddr = (x >> 10) & 15;
    d->raddr = (x >> 14) & 15;
    d->wdata = uint16_t(x >> 3);
    d->wmask = (x >> 18) & 3;
    d->wide_in[0] = x; d->wide_in[1] = ~x; d->wide_in[2] = (x >> 7) & 0x3f;
  }
  for (int k = 0; k < 2; ++k) {
    printf("memory %d:", k);
    for (int i = 0; i < 16; ++i) printf(" %04x", unsigned(*element(d, k, i)));
    printf("\n");
  }
  d->final();
  delete d;
  return 0;
}
