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

// C7 host values and C9 assert state end to end (FOLDSIM_PROFILE): a host on the kernel (foldsim_emul: the kernel's
// top, the shell and a simulator built with --profile, in Verilator) sets a host window's bounds through the
// kernel's PROF_HIN registers and reads PROF_HIN_INFO's LATE and PROF_ASSERT, through the control port
// (shell/include/foldsim_prof.h). Built by test/Simulation/shell-profile-host.test; the target is
// test/Simulation/Inputs/prof_kernel/kern.sv around Inputs/prof_kernel/prof_chain.sv (HOSTWIN, ASSERT).
//
//   foldsim_hin_host <dir> --lo LSB --hi LSB --win A,B [--win2 A,B --at K] [--mask M] [--wide]
//   foldsim_hin_host <dir> --assert [--mask M]
//
// --lo / --hi: the bit offsets of the window's bounds in prof_hin (foldsim_sim.json profile.host_inputs; each a
// target cycle's tick bits). --win A,B: the window [c0 + A, c0 + B), applied while the target is stopped at c0 (its
// cycles since the simulator's reset), before the run's start at c0 + 1. --win2 A,B --at K: a second window,
// [t + A, t + B), applied while the target runs, t the first TCYCLES read at or past c0 + K. Exact when no instance
// had reached a cycle the change moves in or out of the window (LATE 0); else the simulator raises prof_hin_late
// (LATE 1). --wide: each read of a profile
// register reads its whole 16-byte window (the card's control path; no read has a side effect).
// Checked on the way: a value staged and not applied is not the simulator's (PROF_HIN_CTRL [0] clear, the stream
// as without it); APPLY written again applies the same value; the staged words read back.
// The run, as foldsim_prof_host's: the stream drained while it runs and after the stop at c1, into <dir>/profile1.bin;
// <dir>/run1.txt: `<go cycle> <c1> <mask> <phase> <enabled at> <lo> <hi> <lo2> <hi2>` (the bounds as the target cycles
// they are; lo2 = lo, hi2 = hi without --win2) for the reference bench (tb_prof_kern.sv HOSTWIN). Printed: LATE.
//
// --assert (a simulator built with --profile-assert-stop; run it with --mask 0): PROF_ASSERT is present and clear
// before the run; the run is let go until PROF_ASSERT [0] is set; the simulator then holds itself: TCYCLES stays
// (read twice, 1000 status reads apart). Printed: ASSERT <before> <after> HELD yes|no <TCYCLES since the simulator's
// reset>; the stream, with the asserts' observers (the first failure's cycle), in <dir>/profile1.bin, and
// <dir>/run1.txt (`<go cycle> <TCYCLES held> <mask> 0 <c0>`) for the reference bench (tb_prof_kern.sv ASSERT,
// Verilator --assert).

#include "foldsim_emul.h"
#include "foldsim_prof.h"
#include "foldsim_regs.h"

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

namespace {

foldsim::foldsim_emul kernel;
bool wide = false;

uint32_t rd1(uint32_t off) {
  uint32_t v = 0;
  if (kernel.reg_read(off, &v) != 0) {
    fprintf(stderr, "read of 0x%x failed\n", off);
    exit(1);
  }
  return v;
}

uint32_t rd(uint32_t off) {
  if (!wide || off < FOLDSIM_REG_PROF_BASE || off >= FOLDSIM_REG_PROF_BASE + 0x100)
    return rd1(off);
  uint32_t v = 0;
  for (uint32_t a = off & ~15u; a < (off & ~15u) + 16; a += 4) {
    const uint32_t w = rd1(a);
    if (a == off)
      v = w;
  }
  return v;
}

void wr(uint32_t off, uint32_t v) {
  if (kernel.reg_write(off, v) != 0) {
    fprintf(stderr, "write of 0x%x failed\n", off);
    exit(1);
  }
}

auto reader = [](uint32_t off) { return rd(off); };
auto writer = [](uint32_t off, uint32_t v) { wr(off, v); };

uint64_t tcycles() {
  uint32_t l = rd(FOLDSIM_REG_TCYCLES_LO), h = rd(FOLDSIM_REG_TCYCLES_HI);
  return (uint64_t(h) << 32) | l;
}

uint64_t stop() {
  wr(FOLDSIM_REG_CTRL, 0);
  uint64_t t = tcycles();
  for (;;) {
    const uint64_t u = tcycles();
    if (u == t)
      return t;
    t = u;
  }
}

void wait_idle(const char* what) {
  for (int i = 0; i < 200000; ++i)
    if (!(rd(FOLDSIM_REG_STATUS) & FOLDSIM_STATUS_BUSY))
      return;
  fprintf(stderr, "TIMEOUT: %s\n", what);
  exit(1);
}

unsigned lo_lsb = 0, hi_lsb = 0, tick = 16;

std::vector<uint32_t> window(uint64_t lo, uint64_t hi) {
  std::vector<uint32_t> v;
  foldsim_prof_hin_put(v, lo_lsb, tick, lo);
  foldsim_prof_hin_put(v, hi_lsb, tick, hi);
  return v;
}

} // namespace

int main(int argc, char** argv) {
  if (argc < 2) {
    fprintf(stderr, "usage: %s <dir> --lo LSB --hi LSB --win A,B [--win2 A,B --at K] [--mask M] [--wide] | "
                    "--assert\n", argv[0]);
    return 2;
  }
  const std::string dir = argv[1];
  long a1 = -1, b1 = -1, a2 = -1, b2 = -1, at = -1;
  uint32_t mask = 15;
  bool assert_run = false, has2 = false;
  for (int i = 2; i < argc; ++i) {
    if (!strcmp(argv[i], "--lo") && i + 1 < argc)
      lo_lsb = unsigned(strtoul(argv[++i], nullptr, 0));
    else if (!strcmp(argv[i], "--hi") && i + 1 < argc)
      hi_lsb = unsigned(strtoul(argv[++i], nullptr, 0));
    else if (!strcmp(argv[i], "--win") && i + 1 < argc)
      sscanf(argv[++i], "%ld,%ld", &a1, &b1);
    else if (!strcmp(argv[i], "--win2") && i + 1 < argc)
      has2 = sscanf(argv[++i], "%ld,%ld", &a2, &b2) == 2;
    else if (!strcmp(argv[i], "--at") && i + 1 < argc)
      at = strtol(argv[++i], nullptr, 0);
    else if (!strcmp(argv[i], "--mask") && i + 1 < argc)
      mask = uint32_t(strtoul(argv[++i], nullptr, 0));
    else if (!strcmp(argv[i], "--wide"))
      wide = true;
    else if (!strcmp(argv[i], "--assert"))
      assert_run = true;
  }
  if (kernel.init() != 0)
    return 1;
  foldsim_prof_info_t info;
  if (!foldsim_prof_info(reader, &info)) {
    printf("no profile registers\n");
    return 1;
  }
  tick = info.tick_bits;
  wr(FOLDSIM_REG_CTRL, 1);
  wait_idle("finished its reset");
  const uint64_t c0 = stop();
  foldsim_prof_setup(reader, writer, mask, 0, true);

  if (assert_run) {
    const int before = foldsim_prof_assert(reader);
    printf("hin bits %u\n", foldsim_prof_hin_bits(reader));
    wr(FOLDSIM_REG_CMD, FOLDSIM_CMD_START);
    wr(FOLDSIM_REG_CTRL, 1);
    std::vector<uint64_t> words;
    int after = before;
    for (int i = 0; i < 400000 && after == 0; ++i) {
      foldsim_prof_drain(reader, writer, words, 2);
      after = foldsim_prof_assert(reader);
    }
    // Held: TCYCLES stays while the endpoint is still let run (CTRL run 1).
    const uint64_t t1 = tcycles();
    for (int i = 0; i < 1000; ++i)
      rd(FOLDSIM_REG_STATUS);
    const uint64_t t2 = tcycles();
    for (int quiet = 0; quiet < 4;)
      quiet = foldsim_prof_drain(reader, writer, words) ? 0 : quiet + 1;
    const uint32_t lost = rd(FOLDSIM_REG_PROF_LOST);
    if (!foldsim_prof_save((dir + "/profile1.bin").c_str(), words))
      return 1;
    FILE* f = fopen((dir + "/run1.txt").c_str(), "w");
    fprintf(f, "%llu %llu %u %u %lld\n", (unsigned long long)(c0 + 1), (unsigned long long)t2, mask, 0u,
            (long long)c0);
    fclose(f);
    printf("ASSERT %d %d HELD %s %llu; %zu words, lost %u\n", before, after, t1 == t2 ? "yes" : "no",
           (unsigned long long)t2, words.size(), lost);
    const bool ok = before == 0 && after == 1 && t1 == t2 && lost == 0;
    printf("%s\n", ok ? "PASSED" : "FAILED");
    return ok ? 0 : 1;
  }

  const uint32_t bits = foldsim_prof_hin_bits(reader);
  printf("hin bits %u, assert %d\n", bits, foldsim_prof_assert(reader));
  if (!bits || a1 < 0) {
    printf("FAILED: no host values, or no --win\n");
    return 1;
  }
  bool ok = true;
  const uint64_t lo1 = c0 + a1, hi1 = c0 + b1;
  // A value staged, not applied: not the simulator's yet (PROF_HIN_CTRL [0] clear); the words read back.
  const std::vector<uint32_t> w1 = window(lo1, hi1);
  for (size_t i = 0; i < w1.size(); ++i)
    wr(FOLDSIM_REG_PROF_HIN_WORD(i), w1[i]);
  const bool staged_only = !(rd(FOLDSIM_REG_PROF_HIN_CTRL) & FOLDSIM_PROF_HIN_APPLIED);
  bool readback = true;
  for (size_t i = 0; i < w1.size(); ++i)
    readback &= rd(FOLDSIM_REG_PROF_HIN_WORD(i)) == w1[i];
  // Applied (twice, as a control path that repeats a write: the same value).
  ok &= foldsim_prof_hin_set(reader, writer, w1);
  wr(FOLDSIM_REG_PROF_HIN_CTRL, FOLDSIM_PROF_HIN_APPLY);
  const bool applied = (rd(FOLDSIM_REG_PROF_HIN_CTRL) & FOLDSIM_PROF_HIN_APPLIED) != 0;
  printf("staged only %d, read back %d, applied %d\n", staged_only, readback, applied);
  ok &= staged_only && readback && applied;

  uint64_t lo2 = lo1, hi2 = hi1;
  wr(FOLDSIM_REG_CMD, FOLDSIM_CMD_START);
  wr(FOLDSIM_REG_CTRL, 1);
  std::vector<uint64_t> words;
  bool second = !has2;
  uint64_t applied_at = 0, set_at = 0;
  for (int i = 0; i < 200000; ++i) {
    if (!second && (applied_at = tcycles()) >= c0 + uint64_t(at)) {
      lo2 = applied_at + a2;
      hi2 = applied_at + b2;
      ok &= foldsim_prof_hin_set(reader, writer, window(lo2, hi2));
      set_at = tcycles();
      second = true;
    }
    foldsim_prof_drain(reader, writer, words, 2);
    if (second && !(rd(FOLDSIM_REG_STATUS) & FOLDSIM_STATUS_BUSY))
      break;
  }
  const uint64_t c1 = stop();
  for (int quiet = 0; quiet < 4;)
    quiet = foldsim_prof_drain(reader, writer, words) ? 0 : quiet + 1;
  const bool late = foldsim_prof_hin_late(reader);
  const uint32_t lost = rd(FOLDSIM_REG_PROF_LOST);
  if (!foldsim_prof_save((dir + "/profile1.bin").c_str(), words))
    return 1;
  FILE* f = fopen((dir + "/run1.txt").c_str(), "w");
  fprintf(f, "%llu %llu %u %u %lld %llu %llu %llu %llu\n", (unsigned long long)(c0 + 1), (unsigned long long)c1,
          mask, 0u, (long long)c0, (unsigned long long)lo1, (unsigned long long)hi1, (unsigned long long)lo2,
          (unsigned long long)hi2);
  fclose(f);
  printf("run: target cycles %llu to %llu; window [%llu, %llu)", (unsigned long long)c0, (unsigned long long)c1,
         (unsigned long long)lo1, (unsigned long long)hi1);
  if (has2)
    printf(", then [%llu, %llu) applied from TCYCLES %llu (%llu when done)", (unsigned long long)lo2,
           (unsigned long long)hi2, (unsigned long long)applied_at, (unsigned long long)set_at);
  printf("; %zu words, lost %u\nLATE %d\n", words.size(), lost, late);
  ok &= lost == 0 && !words.empty();
  printf("%s\n", ok ? "PASSED" : "FAILED");
  return ok ? 0 : 1;
}
