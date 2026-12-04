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

// A host's side of the kernel's profile stream registers (shell/rtl/foldsim_prof.sv, FOLDSIM_REG_PROF_* in
// foldsim_regs.h), for any runtime: register access is the caller's, as two callables,
//   uint32_t read(uint32_t offset)      void write(uint32_t offset, uint32_t value)
// on the kernel's control port. The words go to `<run>/profile.bin` as the stream was received (64-bit words, little
// endian), for tools/foldsim/foldsim_profile.py decode with the simulator's foldsim_sim.json.
//
//   foldsim_prof_info(read, &info)          the block's description; false in a kernel without it
//   foldsim_prof_setup(read, write, mask, phase, enable)
//                                           sampling at every T with ((T ^ phase) & mask) == 0; call it while the
//                                           target takes no step (stopped or held: foldsim_regs.h)
//   foldsim_prof_drain(read, write, words, max)
//                                           pops the words the FIFO holds now (at most max), appends them;
//                                           refuses a block before version 2 (the pop by a write)
//   foldsim_prof_save(path, words)          writes them as profile.bin
//   foldsim_prof_ring_on(read, write, addr, log2)
//                                           C6 (a kernel built with --profile-ring): the stream goes to a ring of
//                                           2^log2 words at device address addr (4 KiB aligned; the caller's
//                                           buffer) instead of MMIO pops; set it while the target takes no step
//                                           and the FIFO is empty
//   foldsim_prof_ring_drain(read, write, mem_read, addr, log2, rp, words)
//                                           the words written since rp (one WP read; the ring's wrap is the
//                                           helper's), appended; rp advanced and handed back (RING_RP)
//   foldsim_prof_hold_at(read, write, frames, enable)
//                                           C10 (a kernel built with --hold-at): the simulator holds itself once it
//                                           has started `frames` frames (target cycles since its reset), exactly
//                                           there; enable false lets it go on. False in a kernel without it
//   foldsim_prof_held(read), foldsim_prof_frames(read)
//                                           whether it is held now; the frames it has started (read while held)
//   foldsim_prof_snap_start(read, write), foldsim_prof_snap_done(read)
//                                           C10 (--snapshot-port): the readout of the held simulator's state, onto
//                                           the stream as records of kind 6 (foldsim_profile.py snapshot), started;
//                                           whether it is done (its words may still be in the FIFO or the ring)

#pragma once

#include "foldsim_regs.h"

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <vector>

struct foldsim_prof_info_t {
  uint32_t tick_bits;   // the simulator's tick bits: prof_mask's and prof_phase's
  uint32_t version;     // the block's
  uint32_t depth_log2;  // log2 of the FIFO's words
};

template <typename Read> inline bool foldsim_prof_info(Read&& read, foldsim_prof_info_t* info) {
  const uint32_t w = read(FOLDSIM_REG_PROF_INFO);
  if (!FOLDSIM_PROF_PRESENT(w))
    return false;
  info->tick_bits = FOLDSIM_PROF_TICK_BITS(w);
  info->version = FOLDSIM_PROF_VERSION(w);
  info->depth_log2 = FOLDSIM_PROF_DEPTH_LOG2(w);
  return true;
}

// Sampling settings: mask and phase first, then enable, each a register of its own (the block applies a write at
// once). False in a kernel without the block.
template <typename Read, typename Write>
inline bool foldsim_prof_setup(Read&& read, Write&& write, uint32_t mask, uint32_t phase, bool enable) {
  foldsim_prof_info_t info;
  if (!foldsim_prof_info(read, &info))
    return false;
  write(FOLDSIM_REG_PROF_MASK, mask);
  write(FOLDSIM_REG_PROF_PHASE, phase);
  write(FOLDSIM_REG_PROF_CTRL, enable ? FOLDSIM_PROF_CTRL_ENABLE : 0u);
  return true;
}

// The words in the FIFO now (one STATUS read; nothing else pops them), at most `max`, appended to `words`: each read
// as its low then its high half, then popped by a write of PROF_WORDS with the pops so far plus one (version 2: no
// read has a side effect, and a write the control path repeats pops once). Returns how many; a caller drains until it
// has what it needs, or until the target is stopped and the FIFO stays empty. *status, if given: the STATUS read.
// Refused by name (the program exits): a block of version 1, whose high half's read popped the word -- an image built
// before it, which a card's control path drains wrongly (it reads more than the register asked for).
template <typename Read, typename Write>
inline size_t foldsim_prof_drain(Read&& read, Write&& write, std::vector<uint64_t>& words, size_t max = SIZE_MAX,
                                 uint32_t* status = nullptr) {
  const uint32_t info = read(FOLDSIM_REG_PROF_INFO);
  if (!FOLDSIM_PROF_PRESENT(info) || FOLDSIM_PROF_VERSION(info) < FOLDSIM_PROF_POP_VERSION) {
    fprintf(stderr,
            "foldsim_prof_drain: refused: the kernel's profile block is %s%u (PROF_INFO 0x%08x); this host pops by a "
            "write of PROF_WORDS (version %u): rebuild the image\n",
            FOLDSIM_PROF_PRESENT(info) ? "version " : "absent, ", FOLDSIM_PROF_VERSION(info), info,
            FOLDSIM_PROF_POP_VERSION);
    exit(2);
  }
  const uint32_t s = read(FOLDSIM_REG_PROF_STATUS);
  if (status != nullptr)
    *status = s;
  size_t n = FOLDSIM_PROF_STATUS_WORDS(s);
  if (n > max)
    n = max;
  uint32_t popped = n ? read(FOLDSIM_REG_PROF_WORDS) : 0;
  for (size_t i = 0; i < n; ++i) {
    const uint32_t lo = read(FOLDSIM_REG_PROF_WORD_LO);
    const uint32_t hi = read(FOLDSIM_REG_PROF_WORD_HI);
    words.push_back((uint64_t(hi) << 32) | lo);
    write(FOLDSIM_REG_PROF_WORDS, ++popped);
  }
  return n;
}

// profile.bin: the words, little endian.
inline bool foldsim_prof_save(const char* path, const std::vector<uint64_t>& words) {
  FILE* f = fopen(path, "wb");
  if (f == nullptr)
    return false;
  bool ok = true;
  for (uint64_t w : words) {
    unsigned char b[8];
    for (int i = 0; i < 8; ++i)
      b[i] = (unsigned char)(w >> (8 * i));
    ok &= fwrite(b, 1, 8, f) == 8;
  }
  return (fclose(f) == 0) && ok;
}

// C6: the ring in device memory. False in a kernel without one (RING_CTRL's PRESENT bit).
template <typename Read, typename Write>
inline bool foldsim_prof_ring_on(Read&& read, Write&& write, uint64_t addr, uint32_t log2) {
  if (!(read(FOLDSIM_REG_PROF_RING_CTRL) & FOLDSIM_PROF_RING_PRESENT) || (addr & 4095) || log2 < 9 || log2 > 30)
    return false;
  write(FOLDSIM_REG_PROF_RING_BASE_LO, uint32_t(addr));
  write(FOLDSIM_REG_PROF_RING_BASE_HI, uint32_t(addr >> 32));
  write(FOLDSIM_REG_PROF_RING_LOG2, log2);
  write(FOLDSIM_REG_PROF_RING_CTRL, FOLDSIM_PROF_RING_ON);
  return (read(FOLDSIM_REG_PROF_RING_CTRL) & FOLDSIM_PROF_RING_ON) != 0;
}

// The words the ring holds past *rp (those the kernel had written and acknowledged at the WP read), appended to
// `words`; *rp advanced and written back, so that the kernel may reuse their place. `mem_read(addr, data, bytes)`
// reads device memory (DMA). Returns how many.
template <typename Read, typename Write, typename MemRead>
inline size_t foldsim_prof_ring_drain(Read&& read, Write&& write, MemRead&& mem_read, uint64_t addr, uint32_t log2,
                                      uint32_t* rp, std::vector<uint64_t>& words) {
  const uint32_t wp = read(FOLDSIM_REG_PROF_RING_WP);
  const uint32_t n = wp - *rp, size = 1u << log2;
  if (n == 0)
    return 0;
  const size_t at = words.size();
  words.resize(at + n);
  const uint32_t first = *rp & (size - 1), part = n < size - first ? n : size - first;
  mem_read(addr + 8ull * first, &words[at], 8ull * part);
  if (part < n)
    mem_read(addr, &words[at + part], 8ull * (n - part));
  *rp = wp;
  write(FOLDSIM_REG_PROF_RING_RP, *rp);
  return n;
}

// C10: the simulator held at a frame count. HOLD_AT is written before enable.
template <typename Read, typename Write>
inline bool foldsim_prof_hold_at(Read&& read, Write&& write, uint64_t frames, bool enable) {
  if (!(read(FOLDSIM_REG_PROF_HOLD_CTRL) & FOLDSIM_PROF_HOLD_PRESENT))
    return false;
  write(FOLDSIM_REG_PROF_HOLD_AT_LO, uint32_t(frames));
  write(FOLDSIM_REG_PROF_HOLD_AT_HI, uint32_t(frames >> 32));
  write(FOLDSIM_REG_PROF_HOLD_CTRL, enable ? FOLDSIM_PROF_HOLD_ENABLE : 0u);
  return true;
}

template <typename Read> inline bool foldsim_prof_held(Read&& read) {
  return (read(FOLDSIM_REG_PROF_HOLD_CTRL) & FOLDSIM_PROF_HOLD_HELD) != 0;
}

template <typename Read> inline uint64_t foldsim_prof_frames(Read&& read) {
  const uint32_t lo = read(FOLDSIM_REG_PROF_FRAMES_LO);
  return (uint64_t(read(FOLDSIM_REG_PROF_FRAMES_HI)) << 32) | lo;
}

// C10: the readout started (false in a kernel without it, or while the simulator is not held: the readout takes
// its stores' read ports).
template <typename Read, typename Write> inline bool foldsim_prof_snap_start(Read&& read, Write&& write) {
  if (!(read(FOLDSIM_REG_PROF_SNAP_CTRL) & FOLDSIM_PROF_SNAP_PRESENT) || !foldsim_prof_held(read))
    return false;
  write(FOLDSIM_REG_PROF_SNAP_CTRL, FOLDSIM_PROF_SNAP_START);
  return true;
}

template <typename Read> inline bool foldsim_prof_snap_done(Read&& read) {
  return (read(FOLDSIM_REG_PROF_SNAP_CTRL) & FOLDSIM_PROF_SNAP_DONE) != 0;
}

// C7: host values (a simulator with a host window, foldsim_cycles = "host"): prof_hin's bits, 0 in a kernel without
// them. A value is the names' fields packed as foldsim_sim.json profile.host_inputs gives them ({name, lsb, width});
// foldsim_prof_hin_put sets one field of it.
template <typename Read> inline uint32_t foldsim_prof_hin_bits(Read&& read) {
  return FOLDSIM_PROF_HIN_BITS(read(FOLDSIM_REG_PROF_HIN_INFO));
}

inline void foldsim_prof_hin_put(std::vector<uint32_t>& value, unsigned lsb, unsigned width, uint64_t v) {
  for (unsigned b = 0; b < width; ++b) {
    const unsigned at = lsb + b;
    if (value.size() <= at / 32)
      value.resize(at / 32 + 1, 0);
    const uint32_t bit = 1u << (at % 32);
    value[at / 32] = ((v >> b) & 1) ? (value[at / 32] | bit) : (value[at / 32] & ~bit);
  }
}

// The value staged word by word and applied: the simulator takes all of it in one host cycle. False in a kernel
// without host values, or if `value` has bits past prof_hin's. Applying is idempotent (a write the control
// path repeats applies the same value).
template <typename Read, typename Write>
inline bool foldsim_prof_hin_set(Read&& read, Write&& write, const std::vector<uint32_t>& value) {
  const uint32_t bits = foldsim_prof_hin_bits(read);
  if (!bits)
    return false;
  const size_t words = (bits + 31) / 32;
  for (size_t i = words; i < value.size(); ++i)
    if (value[i])
      return false;
  if (words * 32 > bits && value.size() >= words && (value[words - 1] >> (bits % 32)) != 0)
    return false;
  for (size_t i = 0; i < words; ++i)
    write(FOLDSIM_REG_PROF_HIN_WORD(i), i < value.size() ? value[i] : 0u);
  write(FOLDSIM_REG_PROF_HIN_CTRL, FOLDSIM_PROF_HIN_APPLY);
  return (read(FOLDSIM_REG_PROF_HIN_CTRL) & FOLDSIM_PROF_HIN_APPLIED) != 0;
}

// prof_hin_late: a value was applied after an instance had reached a cycle it moved in or out of a window (that
// window's counts are then not exact). Sticky until the simulator's reset.
template <typename Read> inline bool foldsim_prof_hin_late(Read&& read) {
  return (read(FOLDSIM_REG_PROF_HIN_INFO) & FOLDSIM_PROF_HIN_LATE) != 0;
}

// C9 (--profile-assert-stop): -1 in a kernel without it, else 1 once an assert has failed (the simulator then
// holds itself), 0 before. Sticky until the simulator's reset.
template <typename Read> inline int foldsim_prof_assert(Read&& read) {
  const uint32_t a = read(FOLDSIM_REG_PROF_ASSERT);
  if (!(a & FOLDSIM_PROF_ASSERT_PRESENT))
    return -1;
  return (a & FOLDSIM_PROF_ASSERT_FAILED) ? 1 : 0;
}
