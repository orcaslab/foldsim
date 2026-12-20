// Drives top.sv for 6000 cycles: each Ram written one cycle in sixteen at
// random, each Log for runs of 8 cycles, one in eight; the word and the
// write address (near the read address) changed every 16th cycle, the read
// address every 32nd; prints a checksum of the output every 500 cycles.
#include <cstdio>
#include <cstring>
#include "fscpu_engine.h"

static const fscpu_port_t& port(const char* name) {
  for (uint32_t i = 0; i < fscpu_num_top_ports; ++i)
    if (!strcmp(fscpu_top_ports[i].name, name)) return fscpu_top_ports[i];
  fprintf(stderr, "no port %s\n", name);
  throw 1;
}

int main() {
  fscpu_engine e;
  uint8_t* st = e.top();
  const auto &we = port("we"), &wa = port("wa"), &wd = port("wd"), &ra = port("ra"), &q = port("q");
  uint64_t r = 0x9e3779b97f4a7c15ull, h = 0;
  auto rnd = [&] { r ^= r << 13; r ^= r >> 7; r ^= r << 17; return r; };
  uint8_t logs = 0;
  for (int c = 0; c < 6000; ++c) {
    if (c % 8 == 0) logs = uint8_t(rnd() & rnd() & rnd() & 0xf0);
    st[we.offset] = uint8_t(rnd() & rnd() & rnd() & rnd() & 0x0f) | logs;
    if (c % 32 == 0) st[ra.offset] = uint8_t(rnd() & 63);
    if (c % 16 == 0) {
      st[wa.offset] = st[ra.offset] ^ uint8_t(rnd() & 3);
      const uint32_t v = uint32_t(rnd());
      memcpy(st + wd.offset, &v, 4);
    }
    e.settle();
    for (uint32_t i = 0; i < 4; ++i) h = (h ^ st[q.offset + i]) * 0x100000001b3ull;
    if (c % 500 == 499) printf("c %d %016llx\n", c, (unsigned long long)h);
    e.edge();
  }
  return 0;
}
