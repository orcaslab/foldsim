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

// A state snapshot taken through the kernel (C10): a host on the kernel (foldsim_emul: the kernel's top, the shell and
// a simulator built with --profile --hold-at --snapshot-port, in Verilator) holds the simulator at target cycles it
// names (PROF_HOLD_*), starts its readout there (PROF_SNAP_CTRL) and takes the words from the profile stream (MMIO pops
// of the FIFO, or the ring in device memory), as a runtime would (shell/include/foldsim_prof.h). Built by
// test/Simulation/shell-snapshot.test; the target is test/Simulation/Inputs/cfg_kernel/kern.sv (a run of a design
// started by the control endpoint's start command) around prof_chain.sv.
//
//   foldsim_snap_host <dir> --at F1[,F2,...] [--mask M] [--ring L] [--kreset N]
//
// F: frames (target cycles) since the simulator's reset, in increasing order; `+N` is the start's cycle + N - 1 (the
// target cycle the start command is given in is c0 + 1, c0 the target cycles at the stop before it). --mask M:
// sampling on (MASK M, PHASE 0), so that counter rows share the stream with the readout (and, with --profile-stall,
// hold the target too). --ring L: the stream read from a ring of 2^L words in device memory, not popped by MMIO.
// --kreset N: first the target runs N frames from the kernel's reset, then the kernel is reset again (ap_rst_n, as a
// card's shell does when it reprograms the kernel clock): its frames start again, the target's reset with them, and
// what the target's design does not reset keeps what those N frames left (the run's state at cycle 0 is not known).
//
// The target is let finish its reset and stopped (c0); the hold set at F1 (enable); the start command queued and the
// target let run. At each F: the simulator says it is held (HOLD_CTRL held), its frames started (PROF_FRAMES) are F,
// and stay F while the host waits; the readout is started and its words drained (SNAP done, then the stream until
// it stays empty); the hold moved to the next F (the simulator goes on and holds there), or after the last cleared.
// Once the run is over (busy clear) the target is stopped (c1) and the rest drained. <dir>/profile.bin: the stream's
// words; <dir>/run.txt: `<go cycle> <c1> <F>...` (with --mask also <dir>/prof_run.txt, the counter rows' run for
// tb_prof_kern.sv: `<go cycle> <c1> <mask> 0 <c0>`). PASSED when every hold was at its F and no row was lost.
//
// Device memory (C10-D; a kernel whose simulator has virtual memories, VMEM_BYTES not 0): the region is cleared and
// placed at kVmemBase (VMEM_ZERO) before the run. At each F, held, the controllers are drained first: the region is
// placed again where it is (VMEM_BASE_LO, _HI: they finish every request taken -- the simulator's reads answered
// into its buffers, its writes in memory -- and write their dirty rows back; STATUS VMEM_MOVE until done; its rows
// are no longer said zero, which memory now holds). Then the readout, then the region read (mem_read) to
// <dir>/vmem_<k>.bin (the k-th F's), its bytes from VMEM_BASE. --cfg I=V,...: configuration input I (a run-time
// count, ...) set to V (CFG hold, values, release) before the region is placed and the run starts. Every cycle here
// (c0, c1, F) is in frames: an apply starts the simulator's frames again while TCYCLES runs on (the target's
// held cycle before it), so TCYCLES less the frames at c0 is taken off.

#include "foldsim_emul.h"
#include "foldsim_prof.h"
#include "foldsim_regs.h"

#include <cinttypes>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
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

auto reader = [](uint32_t off) { return rd(off); };
auto writer = [](uint32_t off, uint32_t v) { wr(off, v); };

uint32_t ring_log2 = 0;
constexpr uint64_t kRingAddr = 0x7000'0000ull;
uint32_t ring_rp = 0;
uint64_t ring_words = 0;

size_t pull(std::vector<uint64_t>& words, size_t max = SIZE_MAX) {
  if (!ring_log2)
    return foldsim_prof_drain(reader, writer, words, max);
  const size_t n = foldsim_prof_ring_drain(reader, writer,
                                           [](uint64_t a, void* d, uint64_t b) { kernel.mem_read(a, d, b); },
                                           kRingAddr, ring_log2, &ring_rp, words);
  ring_words += n;
  return n;
}

uint64_t vmem_bytes = 0;
constexpr uint64_t kVmemBase = 0x1'0000'0000ull;

template <typename F> bool poll(uint32_t off, F done) {
  for (int i = 0; i < 200000; ++i)
    if (done(rd(off)))
      return true;
  return false;
}

// The region placed at kVmemBase (cleared and said zero, `fresh`), or placed again where it is (a drain).
bool place_vmem(bool fresh) {
  if (fresh) {
    std::vector<uint8_t> zeros(vmem_bytes, 0);
    if (kernel.mem_write(kVmemBase, zeros.data(), zeros.size()) != 0)
      return false;
  }
  wr(FOLDSIM_REG_VMEM_BASE_LO, uint32_t(kVmemBase));
  wr(FOLDSIM_REG_VMEM_BASE_HI, uint32_t(kVmemBase >> 32));
  if (fresh)
    wr(FOLDSIM_REG_VMEM_ZERO, 1);
  return poll(FOLDSIM_REG_STATUS, [](uint32_t s) { return !(s & FOLDSIM_STATUS_VMEM_MOVE); });
}

}  // namespace

int main(int argc, char** argv) {
  if (argc < 3) {
    fprintf(stderr, "usage: %s <dir> --at F1[,F2,...] [--mask M] [--ring L]\n", argv[0]);
    return 2;
  }
  const std::string dir = argv[1];
  std::vector<std::string> at;
  long mask = -1;
  uint64_t kreset = 0;
  std::vector<std::pair<uint32_t, uint32_t>> cfg;
  for (int i = 2; i < argc; ++i) {
    if (!strcmp(argv[i], "--cfg") && i + 1 < argc) {
      for (char* p = strtok(argv[++i], ","); p; p = strtok(nullptr, ",")) {
        char* eq = strchr(p, '=');
        if (!eq)
          return 2;
        cfg.push_back({uint32_t(strtoul(p, nullptr, 0)), uint32_t(strtoul(eq + 1, nullptr, 0))});
      }
      continue;
    }
    if (!strcmp(argv[i], "--at") && i + 1 < argc) {
      for (char* p = strtok(argv[++i], ","); p; p = strtok(nullptr, ","))
        at.push_back(p);
    } else if (!strcmp(argv[i], "--mask") && i + 1 < argc) {
      mask = strtol(argv[++i], nullptr, 0);
    } else if (!strcmp(argv[i], "--kreset") && i + 1 < argc) {
      kreset = strtoull(argv[++i], nullptr, 0);
    } else if (!strcmp(argv[i], "--ring") && i + 1 < argc) {
      ring_log2 = uint32_t(strtoul(argv[++i], nullptr, 0));
    } else {
      fprintf(stderr, "unknown argument %s\n", argv[i]);
      return 2;
    }
  }
  if (at.empty() || kernel.init() != 0)
    return 1;
  if (rd(FOLDSIM_REG_ID) != FOLDSIM_ID) {
    fprintf(stderr, "not a foldsim kernel\n");
    return 1;
  }
  foldsim_prof_info_t info;
  if (!foldsim_prof_info(reader, &info)) {
    printf("no profile registers\n");
    return 1;
  }
  const uint32_t hc = rd(FOLDSIM_REG_PROF_HOLD_CTRL), sc = rd(FOLDSIM_REG_PROF_SNAP_CTRL);
  printf("profile: tick bits %u; HOLD_CTRL 0x%x (present %d), SNAP_CTRL 0x%x (present %d)\n", info.tick_bits, hc,
         !!(hc & FOLDSIM_PROF_HOLD_PRESENT), sc, !!(sc & FOLDSIM_PROF_SNAP_PRESENT));
  if (!(hc & FOLDSIM_PROF_HOLD_PRESENT) || !(sc & FOLDSIM_PROF_SNAP_PRESENT)) {
    printf("FAILED: no hold or no readout in this kernel\n");
    return 1;
  }
  if (kreset) {
    wr(FOLDSIM_REG_CTRL, 1);
    uint64_t f = 0;
    for (int i = 0; i < 400000 && (f = foldsim_prof_frames(reader)) < kreset; ++i) {
    }
    if (f < kreset) {
      printf("FAILED: the target did not reach %" PRIu64 " frames before the kernel's reset\n", kreset);
      return 1;
    }
    if (kernel.reset() != 0)
      return 1;
    printf("kernel reset after %" PRIu64 " frames, now %" PRIu64 "\n", f, foldsim_prof_frames(reader));
  }
  if (!cfg.empty()) {
    wr(FOLDSIM_REG_CFG_CTRL, FOLDSIM_CFG_CTRL_HOLD);
    if (!poll(FOLDSIM_REG_CFG_STATUS, [](uint32_t s) { return (s & FOLDSIM_CFG_STATUS_HELD) != 0; })) {
      printf("FAILED: the configuration not held\n");
      return 1;
    }
    for (auto& [i, v] : cfg)
      wr(FOLDSIM_REG_CFG_VALUE(i), v);
    if (rd(FOLDSIM_REG_CFG_STATUS) & FOLDSIM_CFG_STATUS_ERROR) {
      printf("FAILED: a configuration value refused\n");
      return 1;
    }
    wr(FOLDSIM_REG_CFG_CTRL, 0);
    if (!poll(FOLDSIM_REG_CFG_STATUS, [](uint32_t s) { return !(s & FOLDSIM_CFG_STATUS_APPLYING); })) {
      printf("FAILED: the configuration not applied\n");
      return 1;
    }
    for (auto& [i, v] : cfg)
      printf("configuration input %u = %u\n", i, v);
  }
  vmem_bytes = rd(FOLDSIM_REG_VMEM_BYTES) | (uint64_t(rd(FOLDSIM_REG_VMEM_BYTES_HI)) << 32);
  if (vmem_bytes) {
    printf("device memory: %" PRIu64 " bytes of virtual memories\n", vmem_bytes);
    if (!place_vmem(true)) {
      printf("FAILED: the region not placed\n");
      return 1;
    }
  }
  // The reset finished, the target stopped.
  wr(FOLDSIM_REG_CTRL, 1);
  for (int i = 0; i < 200000 && (rd(FOLDSIM_REG_STATUS) & FOLDSIM_STATUS_BUSY); ++i) {
  }
  // (Target cycles here are the simulator's frames, counted from its reset: TCYCLES runs on across a
  // configuration's apply, the frames start again, so the two differ by the cycles before the apply.)
  const uint64_t base = stop() - foldsim_prof_frames(reader);
  auto stop_frames = [&] { return stop() - base; };
  const uint64_t c0 = stop_frames();
  std::vector<uint64_t> frames_at;
  for (auto& s : at)
    frames_at.push_back(s[0] == '+' ? c0 + strtoull(s.c_str() + 1, nullptr, 0) : strtoull(s.c_str(), nullptr, 0));
  if (mask >= 0)
    foldsim_prof_setup(reader, writer, uint32_t(mask), 0, true);
  if (ring_log2 && !foldsim_prof_ring_on(reader, writer, kRingAddr, ring_log2)) {
    printf("FAILED: no profile ring\n");
    return 1;
  }
  foldsim_prof_hold_at(reader, writer, frames_at[0], true);
  std::vector<uint64_t> words;
  wr(FOLDSIM_REG_CMD, FOLDSIM_CMD_START);
  wr(FOLDSIM_REG_CTRL, 1);
  bool ok = true;
  for (size_t k = 0; k < frames_at.size(); ++k) {
    const uint64_t f = frames_at[k];
    int polls = 0;
    while (!foldsim_prof_held(reader)) {
      pull(words, 4);
      if (++polls > 400000) {
        printf("FAILED: not held at %" PRIu64 " (frames %" PRIu64 ")\n", f, foldsim_prof_frames(reader));
        return 1;
      }
    }
    const uint64_t n0 = foldsim_prof_frames(reader);
    // (Held: the frames stay while the host waits, the stream drains.)
    for (int i = 0; i < 16; ++i)
      pull(words, 4);
    const uint64_t n1 = foldsim_prof_frames(reader);
    const bool held = foldsim_prof_held(reader);
    const size_t before = words.size();
    // (Device memory: the controllers drained, as the readout takes the read buffers.)
    if (vmem_bytes && !place_vmem(false)) {
      printf("FAILED: device memory not drained at %" PRIu64 "\n", f);
      return 1;
    }
    if (!foldsim_prof_snap_start(reader, writer)) {
      printf("FAILED: the readout did not start at %" PRIu64 "\n", f);
      return 1;
    }
    for (polls = 0; !foldsim_prof_snap_done(reader); ++polls) {
      pull(words, 8);
      if (polls > 400000) {
        printf("FAILED: the readout at %" PRIu64 " did not finish\n", f);
        return 1;
      }
    }
    for (int quiet = 0; quiet < 4;)
      quiet = pull(words) ? 0 : quiet + 1;
    if (vmem_bytes) {
      std::vector<uint8_t> image(vmem_bytes);
      const std::string name = dir + "/vmem_" + std::to_string(k) + ".bin";
      FILE* fv = fopen(name.c_str(), "wb");
      if (kernel.mem_read(kVmemBase, image.data(), image.size()) != 0 || !fv ||
          fwrite(image.data(), 1, image.size(), fv) != image.size()) {
        printf("FAILED: device memory not read at %" PRIu64 "\n", f);
        return 1;
      }
      fclose(fv);
    }
    const bool exact = n0 == f && n1 == f && held && foldsim_prof_frames(reader) == f;
    printf("at %" PRIu64 ": held, frames %" PRIu64 " then %" PRIu64 "%s; readout done, %zu stream words since\n", f,
           n0, n1, exact ? " (exact)" : " (NOT exact)", words.size() - before);
    ok &= exact;
    if (k + 1 < frames_at.size())
      foldsim_prof_hold_at(reader, writer, frames_at[k + 1], true);
    else
      foldsim_prof_hold_at(reader, writer, 0, false);
  }
  // The run finished, the target stopped, the rest drained.
  for (int i = 0; i < 400000; ++i) {
    pull(words, 4);
    if (!(rd(FOLDSIM_REG_STATUS) & FOLDSIM_STATUS_BUSY))
      break;
  }
  const uint64_t c1 = stop_frames();
  for (int quiet = 0; quiet < 4;)
    quiet = pull(words) ? 0 : quiet + 1;
  const uint32_t lost = rd(FOLDSIM_REG_PROF_LOST);
  if (!foldsim_prof_save((dir + "/profile.bin").c_str(), words)) {
    fprintf(stderr, "profile.bin: not written\n");
    return 1;
  }
  FILE* fo = fopen((dir + "/run.txt").c_str(), "w");
  fprintf(fo, "%" PRIu64 " %" PRIu64, c0 + 1, c1);
  for (uint64_t f : frames_at)
    fprintf(fo, " %" PRIu64, f);
  fprintf(fo, "\n");
  fclose(fo);
  // (--mask: the counter rows' run, as test/Simulation/Inputs/prof_kernel/tb_prof_kern.sv reads it: sampling set
  // at c0, the start at c0 + 1.)
  if (mask >= 0) {
    fo = fopen((dir + "/prof_run.txt").c_str(), "w");
    fprintf(fo, "%" PRIu64 " %" PRIu64 " %ld 0 %" PRIu64 "\n", c0 + 1, c1, mask, c0);
    fclose(fo);
  }
  if (ring_log2)
    printf("ring of 2^%u words: %" PRIu64 " words read, %" PRIu64 " wraps\n", ring_log2, ring_words,
           ring_words >> ring_log2);
  printf("run: target cycles %" PRIu64 " to %" PRIu64 ", go at %" PRIu64 "; %zu words, lost %u\n", c0, c1, c0 + 1,
         words.size(), lost);
  ok &= lost == 0;
  printf("%s\n", ok ? "PASSED" : "FAILED");
  return ok ? 0 : 1;
}
