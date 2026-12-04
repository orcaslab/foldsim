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

// The profile stream's registers end to end (FOLDSIM_PROFILE): a host on the kernel (foldsim_emul: the kernel's
// top, the shell and a simulator built with --profile, in Verilator) reads the profile of a run as a runtime would,
// through the control port (shell/include/foldsim_prof.h). Built by test/Simulation/shell-profile.test; the target
// is test/Simulation/Inputs/cfg_kernel/kern.sv (a run of a design started by the control endpoint's start command)
// around a design whose leaves have observers.
//
//   foldsim_prof_host <dir> [--mask M] [--phase P | --edge] [--cfg | --counts a,b,...] [--lost] [--trace] [--wide]
//                     [--v1]
//
// --wide: each read of a profile register reads the four registers of its 16-byte window, in address order, as a
// card's control path did (T2 card run 1203_042935: a read of PROF_STATUS read PROF_WORD_HI too); a block of version
// 2 has no read with a side effect, so the stream is the same. --v1: the version-1 drain (PROF_WORD_HI's read pops),
// for a kernel built with the version-1 block (test/Simulation/Inputs/prof_kernel/foldsim_prof_v1.sv): with --wide
// its pops are more than its words, and the run fails; foldsim_prof_drain refuses such a block by name.
//
// --trace (C6, a simulator with trace records): PROF_CTRL's trace bit set with sampling; the records are in the
// same stream (kind 2). --ring L (C6, a kernel built with --profile-ring): the stream read from a ring of 2^L words
// in device memory (the emulator's), not popped by MMIO.
// --drain-reset K (a kernel with the drain-then-reset, foldsim_afu_reset): the second run follows the host's
// drain-then-reset instead of the emulator's reset, started K status reads after the target was let run with the
// stream on and nothing drained, so the ring master (--ring) has its writes in flight; the sequence must end DONE
// (not REFUSED) and the second run must be as exact as after a plain reset.
//
// Two runs of the target, each from the simulator's reset: the first after the kernel's; the second after the
// kernel's reset again, or with --cfg (a kernel with FoldScout's configuration registers) after a configuration's
// apply, which resets the simulator side alone. Between them the stream is left with words in the FIFO, which the
// reset empties. A run:
//   - The target is let finish its reset (the control endpoint's 64 cycles) and stopped (CTRL run 0): it takes no
//     step, the endpoint's count of target cycles (TCYCLES) stays. Sampling is set then (MASK, PHASE, enable), at
//     c0 = the target cycles since the simulator's reset (--edge: the phase c0 + 1, a sample in the cycle the
//     simulator is stopped in, whose cut may lack instances that took their state pass of it); after an apply sampling is on from the simulator's reset
//     on (the settings survive the apply), so nothing changes at c0.
//   - The start command is queued and the target let run: the endpoint gives the target cycle c0 with no command
//     (the command reaches the queue's head as it finishes) and the start at cycle c0 + 1. The words are drained
//     while the target runs; once the run is over (busy clear) the target is stopped again, at c1, and the rest
//     drained.
// --counts a,b,...: (a kernel with FoldScout's registers) sampling set once with the target stopped after the kernel's
// reset, then a run for each value: input 0 (a run-time count) applied at it, the run from the apply's reset.
// --lost: a run passes with rows dropped (LOST); without it a lost row fails it.
//   - <dir>/profile<r>.bin: the words; <dir>/run<r>.txt: `<go cycle> <c1> <mask> <phase> <enabled at>` (enabled at:
//     c0, or -1 from the simulator's reset on) for the reference bench (tb_prof_kern.sv), which runs the RTL for the
//     same cycles. Printed: the words, PROF_WORDS (the pops the block counted), LOST.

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

bool wide = false;  // --wide: a read of a profile register reads its whole 16-byte window, as a card's control path did
bool v1 = false;    // --v1: the version-1 drain (the high half's read pops), for a block of version 1

uint32_t rd1(uint32_t off) {
  uint32_t v = 0;
  if (kernel.reg_read(off, &v) != 0) {
    fprintf(stderr, "read of 0x%x failed\n", off);
    exit(1);
  }
  return v;
}

uint32_t rd(uint32_t off) {
  if (!wide || off < FOLDSIM_REG_PROF_BASE || off >= FOLDSIM_REG_PROF_BASE + 0x60)
    return rd1(off);
  // The window's four registers, in address order (T2 card run 1203_042935: a read of PROF_STATUS read
  // PROF_WORD_HI too); the one asked for is returned.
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

template <typename F> void poll(uint32_t off, F done, const char* what) {
  for (int i = 0; i < 200000; ++i)
    if (done(rd(off)))
      return;
  fprintf(stderr, "TIMEOUT: %s\n", what);
  exit(1);
}

void wait_idle(const char* what) {
  poll(FOLDSIM_REG_STATUS, [](uint32_t s) { return !(s & FOLDSIM_STATUS_BUSY); }, what);
}

uint64_t tcycles() {
  uint32_t l = rd(FOLDSIM_REG_TCYCLES_LO), h = rd(FOLDSIM_REG_TCYCLES_HI);
  return (uint64_t(h) << 32) | l;
}

// The target stopped: no token of the endpoint's next cycle is offered, and its count of target cycles stays.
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

auto reader = [](uint32_t off) { return rd(off); };
auto writer = [](uint32_t off, uint32_t v) { wr(off, v); };

uint32_t mask = 15, phase = 0;
bool edge = false;  // --edge: the phase puts a sample at the cycle the target is stopped in (T = c0 + 1)
bool allow_lost = false;  // --lost: rows may be dropped (a stream drained slower than it is made)
bool trace = false;  // --trace: the trace records on (C6)
uint32_t ring_log2 = 0;  // --ring L: the stream through a ring of 2^L words in device memory (C6), not MMIO pops
constexpr uint64_t kRingAddr = 0x7000'0000ull;
uint32_t ring_rp = 0;
long drain_k = -1;  // --drain-reset K
uint64_t ring_words = 0;  // words read from the ring since it was turned on (wraps: ring_words >> ring_log2)

// The stream's words now: from the ring, or popped by MMIO (at most max).
size_t pull(std::vector<uint64_t>& words, size_t max = SIZE_MAX) {
  if (!ring_log2 && v1) {
    // Version 1's drain: the words STATUS counts, each its low half then its high half, whose read popped it.
    size_t n = FOLDSIM_PROF_STATUS_WORDS(rd(FOLDSIM_REG_PROF_STATUS));
    n = n < max ? n : max;
    for (size_t i = 0; i < n; ++i) {
      const uint32_t lo = rd(FOLDSIM_REG_PROF_WORD_LO);
      words.push_back((uint64_t(rd(FOLDSIM_REG_PROF_WORD_HI)) << 32) | lo);
    }
    return n;
  }
  if (!ring_log2)
    return foldsim_prof_drain(reader, writer, words, max);
  const size_t n = foldsim_prof_ring_drain(reader, writer,
                                           [](uint64_t a, void* d, uint64_t b) { kernel.mem_read(a, d, b); },
                                           kRingAddr, ring_log2, &ring_rp, words);
  ring_words += n;
  return n;
}
std::string dir;
uint64_t popped = 0;  // words this host popped since the kernel's reset

// The FIFO's state after a reset of the simulator side: empty, and what is kept.
void after_reset(const char* what) {
  const uint32_t s = rd(FOLDSIM_REG_PROF_STATUS);
  printf("after %s: words in the FIFO %u, status 0x%08x, PROF_WORDS %u, CTRL %u, MASK 0x%x, PHASE %u\n", what,
         FOLDSIM_PROF_STATUS_WORDS(s), s, rd(FOLDSIM_REG_PROF_WORDS), rd(FOLDSIM_REG_PROF_CTRL),
         rd(FOLDSIM_REG_PROF_MASK), rd(FOLDSIM_REG_PROF_PHASE));
}

// A run from the simulator's reset; base: TCYCLES at that reset. set: sampling is set at the stop.
bool run(int r, uint64_t base, bool set) {
  wr(FOLDSIM_REG_CTRL, 1);
  wait_idle("finished its reset");
  const uint64_t c0 = stop() - base;
  if (edge)
    phase = uint32_t(c0 + 1) & mask;
  if (set && !foldsim_prof_setup(reader, writer, mask, phase, true)) {
    printf("no profile registers\n");
    return false;
  }
  // C6: the trace records on too (set with the target stopped, as sampling).
  if (set && trace)
    wr(FOLDSIM_REG_PROF_CTRL, FOLDSIM_PROF_CTRL_ENABLE | FOLDSIM_PROF_CTRL_TRACE);
  if (set && ring_log2) {
    if (!foldsim_prof_ring_on(reader, writer, kRingAddr, ring_log2)) {
      printf("no profile ring\n");
      return false;
    }
    ring_rp = 0;
    ring_words = 0;
  }
  std::vector<uint64_t> words;
  wr(FOLDSIM_REG_CMD, FOLDSIM_CMD_START);
  wr(FOLDSIM_REG_CTRL, 1);
  // A few words at a time while it runs (each costs two register reads, slower than the target makes them at a
  // period of 16: the FIFO holds the rest), so that the target is stopped soon after the run.
  size_t running = 0;
  for (int i = 0; i < 200000; ++i) {
    running += pull(words, 2);
    if (!(rd(FOLDSIM_REG_STATUS) & FOLDSIM_STATUS_BUSY))
      break;
  }
  const uint64_t c1 = stop() - base;
  // The rest, until the FIFO stays empty (the simulator's own queues drain into it).
  for (int quiet = 0; quiet < 4;)
    quiet = pull(words) ? 0 : quiet + 1;
  if (!ring_log2)
    popped += words.size();
  else
    printf("run %d: ring of 2^%u words: %llu words read, %llu wraps, WP %u\n", r, ring_log2,
           (unsigned long long)ring_words, (unsigned long long)(ring_words >> ring_log2),
           rd(FOLDSIM_REG_PROF_RING_WP));
  // A pop of the empty FIFO: 0, and not counted.
  const uint32_t empty_hi = rd(FOLDSIM_REG_PROF_WORD_HI);
  // Version 2: a write of PROF_WORDS pops only with the pops so far plus one, so a repeated write (the last value
  // again) pops nothing, nor does a pop of the empty FIFO: PROF_WORDS stays.
  bool pops_kept = true;
  if (!v1 && !ring_log2) {
    const uint32_t p0 = rd(FOLDSIM_REG_PROF_WORDS);
    wr(FOLDSIM_REG_PROF_WORDS, p0);
    wr(FOLDSIM_REG_PROF_WORDS, p0 + 1);
    wr(FOLDSIM_REG_PROF_WORDS, p0 + 1);
    pops_kept = rd(FOLDSIM_REG_PROF_WORDS) == p0;
    if (!pops_kept)
      printf("run %d: a write of PROF_WORDS popped the empty FIFO\n", r);
  }
  const uint32_t s = rd(FOLDSIM_REG_PROF_STATUS);
  const uint32_t lost = rd(FOLDSIM_REG_PROF_LOST), pw = rd(FOLDSIM_REG_PROF_WORDS);
  const std::string bin = dir + "/profile" + std::to_string(r) + ".bin";
  const std::string txt = dir + "/run" + std::to_string(r) + ".txt";
  if (!foldsim_prof_save(bin.c_str(), words)) {
    fprintf(stderr, "%s: not written\n", bin.c_str());
    return false;
  }
  FILE* f = fopen(txt.c_str(), "w");
  fprintf(f, "%llu %llu %u %u %lld\n", (unsigned long long)(c0 + 1), (unsigned long long)c1, mask, phase,
          set ? (long long)c0 : -1ll);
  fclose(f);
  printf("run %d: target cycles %llu to %llu, go at %llu; %zu words (%zu drained while running), PROF_WORDS %u, "
         "popped %llu, lost %u%s; empty WORD_HI 0x%x\n",
         r, (unsigned long long)c0, (unsigned long long)c1, (unsigned long long)(c0 + 1), words.size(), running, pw,
         (unsigned long long)popped, lost, (s & FOLDSIM_PROF_STATUS_LOST) ? " (LOST)" : "", empty_hi);
  return (lost == 0 || allow_lost) && pw == popped && !words.empty() && empty_hi == 0 && pops_kept &&
         FOLDSIM_PROF_STATUS_WORDS(s) == 0;
}

// Leaves the stream with words in the FIFO: the target let run (sampling on) and stopped, nothing drained.
void leave_words() {
  wr(FOLDSIM_REG_CTRL, 1);
  for (int i = 0; i < 8; ++i)
    rd(FOLDSIM_REG_STATUS);
  stop();
  const uint32_t s = rd(FOLDSIM_REG_PROF_STATUS);
  printf("before the reset: words in the FIFO %s\n", FOLDSIM_PROF_STATUS_WORDS(s) ? "some" : "none");
}

// A configuration applied, with the target stopped (the apply needs no target step): input 0 = value, or the
// values as they are (value < 0). The simulator side is reset, the block's settings kept.
// The host's drain-then-reset with the stream running: the target let run (sampling and the ring on, nothing
// drained) and the sequence started after k status reads, then waited for. True when it ends DONE, not REFUSED.
bool drain_reset(long k) {
  if (rd(FOLDSIM_REG_RST_ID) != FOLDSIM_RST_ID) {
    printf("drain-reset: no drain-then-reset block\n");
    return false;
  }
  wr(FOLDSIM_REG_CMD, FOLDSIM_CMD_START);
  wr(FOLDSIM_REG_CTRL, 1);
  for (long i = 0; i < k; ++i)
    rd(FOLDSIM_REG_STATUS);
  const uint32_t wp = ring_log2 ? rd(FOLDSIM_REG_PROF_RING_WP) : 0;
  wr(FOLDSIM_REG_RST_CTRL, FOLDSIM_RST_GO);
  uint32_t s = 0;
  for (int i = 0; i < 200000; ++i)
    if (!((s = rd(FOLDSIM_REG_RST_STATUS)) & FOLDSIM_RST_STATUS_BUSY))
      break;
  const bool done = (s & FOLDSIM_RST_STATUS_DONE) && !(s & (FOLDSIM_RST_STATUS_REFUSED | FOLDSIM_RST_STATUS_BUSY));
  printf("drain-reset after %ld reads (ring WP %u at the go): status 0x%08x%s%s%s%s, gates 0x%x, refused 0x%x, "
         "cycles %u\n", k, wp, s, (s & FOLDSIM_RST_STATUS_DONE) ? " DONE" : "",
         (s & FOLDSIM_RST_STATUS_REFUSED) ? " REFUSED" : "", (s & FOLDSIM_RST_STATUS_DIRTY) ? " DIRTY" : "",
         (s & FOLDSIM_RST_STATUS_BUSY) ? " BUSY" : "", rd(FOLDSIM_REG_RST_GATES), rd(FOLDSIM_REG_RST_REFUSED),
         rd(FOLDSIM_REG_RST_CYCLES));
  return done;
}

void apply(long value) {
  wr(FOLDSIM_REG_CFG_CTRL, FOLDSIM_CFG_CTRL_HOLD);
  poll(FOLDSIM_REG_CFG_STATUS, [](uint32_t s) { return (s & FOLDSIM_CFG_STATUS_HELD) != 0; }, "the target held");
  if (value >= 0)
    wr(FOLDSIM_REG_CFG_VALUE(0), uint32_t(value));
  const uint32_t err = rd(FOLDSIM_REG_CFG_STATUS) & FOLDSIM_CFG_STATUS_ERROR;
  wr(FOLDSIM_REG_CFG_CTRL, 0);
  poll(FOLDSIM_REG_CFG_STATUS, [](uint32_t s) { return !(s & FOLDSIM_CFG_STATUS_APPLYING); }, "the apply");
  if (value >= 0)
    printf("applied input 0 = %ld%s\n", value, err ? ": ERROR" : "");
}

} // namespace

int main(int argc, char** argv) {
  if (argc < 2) {
    fprintf(stderr, "usage: %s <dir> [--mask M] [--phase P | --edge] [--cfg | --counts a,b,...] [--lost] [--trace] [--ring L] [--wide] [--v1]\n", argv[0]);
    return 2;
  }
  dir = argv[1];
  bool cfg = false;
  std::vector<long> counts;
  for (int i = 2; i < argc; ++i) {
    if (!strcmp(argv[i], "--mask") && i + 1 < argc)
      mask = uint32_t(strtoul(argv[++i], nullptr, 0));
    else if (!strcmp(argv[i], "--phase") && i + 1 < argc)
      phase = uint32_t(strtoul(argv[++i], nullptr, 0));
    else if (!strcmp(argv[i], "--cfg"))
      cfg = true;
    else if (!strcmp(argv[i], "--edge"))
      edge = true;
    else if (!strcmp(argv[i], "--trace"))
      trace = true;
    else if (!strcmp(argv[i], "--ring") && i + 1 < argc)
      ring_log2 = uint32_t(strtoul(argv[++i], nullptr, 0));
    else if (!strcmp(argv[i], "--drain-reset") && i + 1 < argc)
      drain_k = strtol(argv[++i], nullptr, 0);
    else if (!strcmp(argv[i], "--lost"))
      allow_lost = true;
    else if (!strcmp(argv[i], "--wide"))
      wide = true;
    else if (!strcmp(argv[i], "--v1"))
      v1 = true;
    else if (!strcmp(argv[i], "--counts") && i + 1 < argc)
      for (char* p = argv[++i]; *p;) {
        counts.push_back(strtol(p, &p, 0));
        if (*p == ',')
          ++p;
      }
  }
  if (kernel.init() != 0)
    return 1;
  if (rd(FOLDSIM_REG_ID) != FOLDSIM_ID) {
    fprintf(stderr, "not a foldsim kernel\n");
    return 1;
  }
  foldsim_prof_info_t info;
  if (!foldsim_prof_info(reader, &info)) {
    printf("no profile registers (0x%08x)\n", rd(FOLDSIM_REG_PROF_INFO));
    return 1;
  }
  printf("profile: tick bits %u, version %u, FIFO 2^%u words, CTRL %u, MASK 0x%x, PHASE %u\n", info.tick_bits,
         info.version, info.depth_log2, rd(FOLDSIM_REG_PROF_CTRL), rd(FOLDSIM_REG_PROF_MASK),
         rd(FOLDSIM_REG_PROF_PHASE));
  after_reset("the kernel's reset");
  if (!counts.empty()) {
    // --counts a,b,...: sampling set once, with the target stopped; then for each value a configuration applied
    // (input 0 = it) and a run from the simulator's reset, sampling on from that reset on.
    wr(FOLDSIM_REG_CTRL, 1);
    wait_idle("finished the kernel's reset");
    stop();
    foldsim_prof_setup(reader, writer, mask, phase, true);
    bool ok = true;
    for (size_t r = 0; r < counts.size(); ++r) {
      apply(counts[r]);
      after_reset("the apply");
      ok &= run(int(r + 1), tcycles(), false);
    }
    printf("%s\n", ok ? "PASSED" : "FAILED");
    return ok ? 0 : 1;
  }
  bool ok = run(1, 0, true);
  if (drain_k >= 0) {
    // The host's drain-then-reset, with the stream running: the kernel's reset, the block's settings back to theirs.
    ok &= drain_reset(drain_k);
    popped = 0;
    after_reset("the drain-then-reset");
    ok &= run(2, 0, true);
  } else if (!cfg) {
    leave_words();
    // The kernel's reset: the block's too, the settings back to theirs.
    kernel.reset();
    popped = 0;
    after_reset("the kernel's reset");
    ok &= run(2, 0, true);
  } else {
    leave_words();
    // A configuration applied (the values as they are).
    apply(-1);
    after_reset("the apply");
    ok &= run(2, tcycles(), false);
  }
  printf("%s\n", ok ? "PASSED" : "FAILED");
  return ok ? 0 : 1;
}
