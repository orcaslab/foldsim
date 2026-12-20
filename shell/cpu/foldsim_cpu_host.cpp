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

// Foldsim-CPU's host: the foldsim kernel's host interface (foldsim_emul.h),
// in-process, around a target compiled by foldsim_cpu.py (fscpu_engine.h).
//
// The host is the kernel's shell in C++: the control endpoint's registers and
// command queue (shell/rtl/foldsim_ctrl.sv), and per memory port of the target
// an AXI4 slave timed by the bank model (model/dram_bank_model.h, DramBankAxi,
// the model foldsim's memory endpoint implements) over one device memory.
//
// One target cycle is one engine cycle: the control endpoint drives the
// target's control inputs and the memory ports their responses; the target
// settles (its combinational phase); the host takes its requests and outputs
// (the samples a clock edge would register); the clock rises; the bank models
// step.
// The target runs only while the host touches a register, each access up to
// FOLDSIM_CPU_MMIO_CYCLES target cycles (16 by default), and only while the
// platform has work: a reset and the cycles after it, a command, a start the
// target has not answered, a DCR read it has not answered, the target busy, a
// memory channel with a transaction in flight. An idle platform holds its
// cycle, so the target's time is the device's, not the host's: a command
// queued while the platform works is taken on the first cycle it is idle (a
// reset at once), and drives the target on the cycle it is taken. Every
// launch then starts on a cycle the device and the commands before it fix,
// counted from the reset's release, where the bank models' DRAM clocks start
// too: a DRAM clock that is no multiple of the core clock meets every launch
// at the same phase, whatever the host's polling.
//
// The target's control ports and memory ports are named by the platform
// binding the build passes (FSCPU_CTL_* and FSCPU_MEM_PREFIX, the kernel
// manifest's [platform.control] and its AXI4 adapter's m_axi_mem_<k>_*).

#include "foldsim_emul.h"
#include "foldsim_regs.h"
#include "dram_bank_model.h"
#include "fscpu_engine.h"

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <memory>
#include <string>
#include <unordered_map>
#include <vector>

#ifndef FSCPU_CTL_RESET
#define FSCPU_CTL_RESET "reset"
#endif
#ifndef FSCPU_CTL_START
#define FSCPU_CTL_START "start"
#endif
#ifndef FSCPU_CTL_BUSY
#define FSCPU_CTL_BUSY "busy"
#endif
#ifndef FSCPU_CTL_DCR_REQ_VALID
#define FSCPU_CTL_DCR_REQ_VALID "dcr_req_valid"
#endif
#ifndef FSCPU_CTL_DCR_REQ_RW
#define FSCPU_CTL_DCR_REQ_RW "dcr_req_rw"
#endif
#ifndef FSCPU_CTL_DCR_REQ_ADDR
#define FSCPU_CTL_DCR_REQ_ADDR "dcr_req_addr"
#endif
#ifndef FSCPU_CTL_DCR_REQ_DATA
#define FSCPU_CTL_DCR_REQ_DATA "dcr_req_data"
#endif
#ifndef FSCPU_CTL_DCR_RSP_VALID
#define FSCPU_CTL_DCR_RSP_VALID "dcr_rsp_valid"
#endif
#ifndef FSCPU_CTL_DCR_RSP_DATA
#define FSCPU_CTL_DCR_RSP_DATA "dcr_rsp_data"
#endif
#ifndef FSCPU_MEM_PREFIX
#define FSCPU_MEM_PREFIX "m_axi_mem_"
#endif
// The shift that takes a target address to its port's channel address: the
// ports interleave by beat (log2 of the ports), or split the space (0).
#ifndef FSCPU_MEM_CHANNEL_SHIFT
#define FSCPU_MEM_CHANNEL_SHIFT 0
#endif

// The command register holds no command (foldsim_regs.vh).
#ifndef FOLDSIM_CMD_NONE
#define FOLDSIM_CMD_NONE 0u
#endif

using namespace foldsim;

namespace {

uint64_t env_or(const char* name, uint64_t value) {
  const char* s = getenv(name);
  return (s != nullptr && s[0] != '\0') ? strtoull(s, nullptr, 0) : value;
}

constexpr uint64_t kPage = 4096;
constexpr uint32_t kQueue = 16;
constexpr uint32_t kResetCycles = 64;

// Device memory: sparse, zero where never written.
class memory_t {
public:
  void write(uint64_t addr, const uint8_t* data, uint64_t size) {
    while (size != 0) {
      const uint64_t o = addr % kPage, n = std::min<uint64_t>(size, kPage - o);
      memcpy(page(addr) + o, data, n);
      addr += n; data += n; size -= n;
    }
  }
  void write_strobed(uint64_t addr, const uint8_t* data, uint32_t size, const uint8_t* strb) {
    for (uint32_t i = 0; i < size; ++i) {
      if ((strb[i / 8] >> (i % 8)) & 1)
        page(addr + i)[(addr + i) % kPage] = data[i];
    }
  }
  void read(uint64_t addr, uint8_t* data, uint64_t size) {
    while (size != 0) {
      const uint64_t o = addr % kPage, n = std::min<uint64_t>(size, kPage - o);
      auto it = pages_.find(addr / kPage);
      if (it == pages_.end()) memset(data, 0, n); else memcpy(data, it->second.get() + o, n);
      addr += n; data += n; size -= n;
    }
  }
private:
  uint8_t* page(uint64_t addr) {
    auto& p = pages_[addr / kPage];
    if (!p) { p.reset(new uint8_t[kPage]); memset(p.get(), 0, kPage); }
    return p.get();
  }
  std::unordered_map<uint64_t, std::unique_ptr<uint8_t[]>> pages_;
};

struct port_t {
  int32_t off = -1;
  uint32_t bits = 0;
  uint32_t bytes() const { return (bits + 7) / 8; }
};

port_t find_port(const std::string& name, bool required = true) {
  for (uint32_t i = 0; i < fscpu_num_top_ports; ++i) {
    if (name == fscpu_top_ports[i].name)
      return {int32_t(fscpu_top_ports[i].offset), fscpu_top_ports[i].bits};
  }
  if (required) {
    fprintf(stderr, "foldsim-cpu: the target has no port %s\n", name.c_str());
    abort();
  }
  return {};
}

// A port's low 64 bits, read and written a cycle many times: copies of a
// constant size (inlined), never a variable-size memcpy (a library call).
inline uint64_t get(const uint8_t* st, const port_t& p) {
  const uint8_t* q = st + p.off;
  uint64_t v;
  switch (std::min<uint32_t>(p.bytes(), 8)) {
  case 1: v = q[0]; break;
  case 2: { uint16_t x; memcpy(&x, q, 2); v = x; break; }
  case 3: { uint16_t x; memcpy(&x, q, 2); v = x | uint64_t(q[2]) << 16; break; }
  case 4: { uint32_t x; memcpy(&x, q, 4); v = x; break; }
  case 8: memcpy(&v, q, 8); break;
  default: {  // 5 to 7 bytes
    uint32_t x; memcpy(&x, q, 4); v = x;
    for (uint32_t i = 4; i < p.bytes(); ++i) v |= uint64_t(q[i]) << (8 * i);
  }
  }
  return p.bits >= 64 ? v : (v & ((uint64_t(1) << p.bits) - 1));
}

inline void put(uint8_t* st, const port_t& p, uint64_t v) {
  uint8_t* q = st + p.off;
  switch (std::min<uint32_t>(p.bytes(), 8)) {
  case 1: q[0] = uint8_t(v); break;
  case 2: { const uint16_t x = uint16_t(v); memcpy(q, &x, 2); break; }
  case 3: { const uint16_t x = uint16_t(v); memcpy(q, &x, 2); q[2] = uint8_t(v >> 16); break; }
  case 4: { const uint32_t x = uint32_t(v); memcpy(q, &x, 4); break; }
  case 8: memcpy(q, &v, 8); break;
  default: {  // 5 to 7 bytes
    const uint32_t x = uint32_t(v); memcpy(q, &x, 4);
    for (uint32_t i = 4; i < p.bytes(); ++i) q[i] = uint8_t(v >> (8 * i));
  }
  }
}

// A memory port of the target: its signals, its bank model and its in-flight state.
struct axi_port_t {
  port_t awvalid, awready, awaddr, awid, awlen, wvalid, wready, wdata, wstrb, wlast,
         arvalid, arready, araddr, arid, arlen, rvalid, rready, rdata, rlast, rid, rresp,
         bvalid, bready, bid, bresp;
  std::unique_ptr<DramBankAxi> mem;
  DramBankAxi::Inputs in;
  std::deque<uint64_t> wr_addr;
  std::vector<std::vector<uint8_t>> rd_data;
  int64_t latency = 0;  // over reads, the R handshake's cycle less the AR's (FOLDSIM_MEM_STAT_LATENCY)
};

} // namespace

class foldsim_emul::Impl {
public:
  Impl() : mmio_cycles_(env_or("FOLDSIM_CPU_MMIO_CYCLES", 16)), stats_(env_or("FOLDSIM_CPU_STATS", 0) != 0) {
    reset_ = find_port(FSCPU_CTL_RESET);
    start_ = find_port(FSCPU_CTL_START);
    busy_ = find_port(FSCPU_CTL_BUSY);
    dcr_valid_ = find_port(FSCPU_CTL_DCR_REQ_VALID);
    dcr_rw_ = find_port(FSCPU_CTL_DCR_REQ_RW);
    dcr_addr_ = find_port(FSCPU_CTL_DCR_REQ_ADDR);
    dcr_data_ = find_port(FSCPU_CTL_DCR_REQ_DATA);
    rsp_valid_ = find_port(FSCPU_CTL_DCR_RSP_VALID);
    rsp_data_ = find_port(FSCPU_CTL_DCR_RSP_DATA);
    for (uint32_t k = 0;; ++k) {
      const std::string p = std::string(FSCPU_MEM_PREFIX) + std::to_string(k) + "_";
      if (find_port(p + "arvalid", false).off < 0) break;
      axi_port_t a;
#define FSCPU_AXI(s) a.s = find_port(p + #s);
      FSCPU_AXI(awvalid) FSCPU_AXI(awready) FSCPU_AXI(awaddr) FSCPU_AXI(awid) FSCPU_AXI(awlen)
      FSCPU_AXI(wvalid) FSCPU_AXI(wready) FSCPU_AXI(wdata) FSCPU_AXI(wstrb) FSCPU_AXI(wlast)
      FSCPU_AXI(arvalid) FSCPU_AXI(arready) FSCPU_AXI(araddr) FSCPU_AXI(arid) FSCPU_AXI(arlen)
      FSCPU_AXI(rvalid) FSCPU_AXI(rready) FSCPU_AXI(rdata) FSCPU_AXI(rlast) FSCPU_AXI(rid) FSCPU_AXI(rresp)
      FSCPU_AXI(bvalid) FSCPU_AXI(bready) FSCPU_AXI(bid) FSCPU_AXI(bresp)
#undef FSCPU_AXI
      axi_.push_back(std::move(a));
    }
    if (axi_.empty() || axi_.size() > 32) {
      fprintf(stderr, "foldsim-cpu: the target has %zu memory ports (%s<k>_*); 1 to 32 are supported\n",
              axi_.size(), FSCPU_MEM_PREFIX);
      abort();
    }
    beat_ = axi_[0].wdata.bytes();
    for (uint32_t i = 0; i < kMemTimings; ++i) mem_t_[i] = kMemTReset[i];
    this->mem_reset();
    t0_ = std::chrono::steady_clock::now();
  }

  ~Impl() {
    if (stats_) {
      const double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0_).count();
      const double comb = cycles_ ? double(eng_.comb_evals()) / cycles_ / fscpu_num_instances : 0.0;
      const double edge = cycles_ ? double(eng_.edge_evals()) / cycles_ / fscpu_num_instances : 0.0;
      fprintf(stderr, "foldsim-cpu: %lu target cycles in %.1f s of wall time (%.0f cycles/s), "
              "%.0f s in the target (%.0f cycles/s), %.2f evaluations per instance per cycle "
              "(%.2f edge + %.2f combinational), %u threads\n",
              (unsigned long)cycles_, s, cycles_ / s, run_s_, cycles_ / std::max(run_s_, 1e-9),
              edge + comb, edge, comb, eng_.threads());
    }
  }

  int reg_write(uint32_t off, uint32_t v) {
    this->run(mmio_cycles_);
    switch (off) {
    case FOLDSIM_REG_CTRL: run_ = v & 1; break;
    case FOLDSIM_REG_CMD_ADDR: cmd_addr_ = v; break;
    case FOLDSIM_REG_CMD_DATA: cmd_data_ = v; break;
    case FOLDSIM_REG_CMD:
      if (queue_.size() < kQueue) {
        queue_.push_back({v & 7, cmd_addr_, cmd_data_});
        if ((v & 7) == FOLDSIM_CMD_DCR_READ) rsp_ready_ = false;
      }
      break;
    case FOLDSIM_REG_MEM_BASE_LO: mem_base_ = (mem_base_ & ~0xffffffffull) | v; break;
    case FOLDSIM_REG_MEM_BASE_HI: mem_base_ = (mem_base_ & 0xffffffffull) | (uint64_t(v) << 32); break;
    case FOLDSIM_REG_MEM_CLOCK: mem_clock_ = v; break;
    case FOLDSIM_REG_MEM_LATENCY: mem_latency_ = v & 0xffff; break;
    case FOLDSIM_REG_MEM_QUEUE: mem_queue_ = v; break;
    case FOLDSIM_REG_MEM_GEOM: mem_geom_ = v & 0x1fff; break;
    case FOLDSIM_REG_MEM_WMARK: mem_wmark_ = v & 0xffff; break;
    case FOLDSIM_REG_MEM_REFI: mem_refi_ = v & 0xffff; break;
    case FOLDSIM_REG_MEM_RFC: mem_rfc_ = v & 0xffff; break;
    default:
      if (off >= FOLDSIM_REG_MEM_TIMING(0) && off < FOLDSIM_REG_MEM_TIMING(kMemTimings))
        mem_t_[(off - FOLDSIM_REG_MEM_TIMING(0)) / 4] = v & 0xfff;
      break; // the bubble rate, virtual memories, telemetry: none here
    }
    return 0;
  }

  int reg_read(uint32_t off, uint32_t* value) {
    this->run(mmio_cycles_);
    uint32_t v = 0;
    switch (off) {
    case FOLDSIM_REG_ID: v = FOLDSIM_ID; break;
    case FOLDSIM_REG_VERSION: v = FOLDSIM_VERSION; break;
    case FOLDSIM_REG_CTRL: v = run_; break;
    case FOLDSIM_REG_STATUS:
      v = (this->busy() ? FOLDSIM_STATUS_BUSY : 0) | (queue_.size() >= kQueue ? FOLDSIM_STATUS_FULL : 0)
        | (rsp_ready_ ? FOLDSIM_STATUS_RSP : 0) | (mem_error_ ? FOLDSIM_STATUS_MEM_ERR : 0);
      break;
    case FOLDSIM_REG_CMD_ADDR: v = cmd_addr_; break;
    case FOLDSIM_REG_CMD_DATA: v = cmd_data_; break;
    case FOLDSIM_REG_DCR_RSP: v = rsp_data_v_; break;
    case FOLDSIM_REG_TCYCLES_LO: case FOLDSIM_REG_HCYCLES_LO: v = uint32_t(cycles_); break;
    case FOLDSIM_REG_TCYCLES_HI: case FOLDSIM_REG_HCYCLES_HI: v = uint32_t(cycles_ >> 32); break;
    case FOLDSIM_REG_MEM_BASE_LO: v = uint32_t(mem_base_); break;
    case FOLDSIM_REG_MEM_BASE_HI: v = uint32_t(mem_base_ >> 32); break;
    case FOLDSIM_REG_MEM_REFRESH: v = mem_refresh_; break;
    // ports; the bank model's horizon (a ring of 512 clocks); read slots; 12-bit timings
    case FOLDSIM_REG_MEM_CAPS: v = uint32_t(axi_.size()) | (5u << 8) | (32u << 12); break;
    case FOLDSIM_REG_MEM_CLOCK: v = mem_clock_; break;
    case FOLDSIM_REG_MEM_LATENCY: v = mem_latency_; break;
    case FOLDSIM_REG_MEM_QUEUE: v = mem_queue_; break;
    case FOLDSIM_REG_MEM_GEOM: v = mem_geom_; break;
    case FOLDSIM_REG_MEM_WMARK: v = mem_wmark_; break;
    case FOLDSIM_REG_MEM_REFI: v = mem_refi_; break;
    case FOLDSIM_REG_MEM_RFC: v = mem_rfc_; break;
    default:
      if (off >= FOLDSIM_REG_MEM_TIMING(0) && off < FOLDSIM_REG_MEM_TIMING(kMemTimings)) {
        v = mem_t_[(off - FOLDSIM_REG_MEM_TIMING(0)) / 4];
      } else if (off >= FOLDSIM_REG_MEM_STATS(0, 0) && off < FOLDSIM_REG_MEM_STATS(axi_.size(), 0)) {
        const uint32_t rel = off - FOLDSIM_REG_MEM_STATS(0, 0);
        const uint32_t p = rel / 0x40u, i = (rel % 0x40u) / 8u;
        const uint64_t x = (i < FOLDSIM_MEM_NUM_STATS) ? this->mem_stat(p, i) : 0;
        v = (rel & 4u) ? uint32_t(x >> 32) : uint32_t(x);
      }
      break; // no classes' finish counters, virtual memories or drain-reset block: they read 0
    }
    *value = v;
    return 0;
  }

  int mem_write(uint64_t addr, const void* data, uint64_t size) {
    ram_.write(addr, static_cast<const uint8_t*>(data), size);
    return 0;
  }

  int mem_read(uint64_t addr, void* data, uint64_t size) {
    ram_.read(addr, static_cast<uint8_t*>(data), size);
    return 0;
  }

private:
  struct cmd_t { uint32_t op, addr, data; };
  static constexpr uint32_t kMemTimings = 18;
  static constexpr uint32_t kMemTReset[kMemTimings] = {2, 2, 2, 4, 6, 2, 6, 6, 6, 14, 19, 2, 5, 2, 2, 6, 2, 2};

  // The platform has work, or a command queued: the status's busy, and what runs the target.
  bool busy() const { return !queue_.empty() || !this->idle(); }

  // No reset or command in progress, none of the cycles a reset lets the target run before its
  // busy counts (it may lag the release), no start or DCR read the target has not answered, the
  // target not busy, every memory channel quiet.
  bool idle() const {
    for (auto& a : axi_) {
      if (!a.mem->idle() || !a.wr_addr.empty()) return false;
    }
    return cur_.op == FOLDSIM_CMD_NONE && reset_count_ == 0 && post_reset_ == 0 && !start_pending_
        && !rsp_pending_ && !target_busy_;
  }

  // The bank models with the settings the registers hold (DramBankModel::Config), each port's channel.
  void mem_reset() {
    DramBankAxi::Config c;
    auto& g = c.model.geom;
    g.log2_pcs = mem_geom_ & 3;
    g.log2_bgs = (mem_geom_ >> 2) & 3;
    g.log2_banks = (mem_geom_ >> 4) & 3;
    g.log2_row_bursts = (mem_geom_ >> 6) & 15;
    g.log2_visit = (mem_geom_ >> 10) & 3;
    g.two_clock_act = (mem_geom_ >> 12) & 1;
    g.rtw_extra = mem_t_[17];
    auto& t = c.model.t;
    t.BL = mem_t_[0]; t.CCDS = mem_t_[1]; t.CCDL = mem_t_[2]; t.CL = mem_t_[3]; t.CWL = mem_t_[4];
    t.RCDRD = mem_t_[5]; t.RCDWR = mem_t_[6]; t.RP = mem_t_[7]; t.RAS = mem_t_[8]; t.RC = mem_t_[9];
    t.RTP = mem_t_[10]; t.WR = mem_t_[11]; t.RRDS = mem_t_[12]; t.RRDL = mem_t_[13]; t.FAW = mem_t_[14];
    t.WTRS = mem_t_[15]; t.WTRL = mem_t_[16];
    c.model.refresh = (mem_refresh_ == FOLDSIM_MEM_REFRESH_OFF) ? DramBankModel::Refresh::Off
                    : (mem_refresh_ == FOLDSIM_MEM_REFRESH_ALL) ? DramBankModel::Refresh::AllBank
                                                                : DramBankModel::Refresh::PerBank;
    c.model.refi = (mem_refresh_ == FOLDSIM_MEM_REFRESH_OFF) ? 0 : mem_refi_;
    c.model.rfc = (mem_refresh_ == FOLDSIM_MEM_REFRESH_OFF) ? 0 : mem_rfc_;
    c.model.read_queue = (mem_queue_ >> 16) & 0xff;
    c.model.write_queue = (mem_queue_ >> 24) & 0xff;
    c.model.wr_high = mem_wmark_ & 0xff;
    c.model.wr_low = (mem_wmark_ >> 8) & 0xff;
    c.model.bursts = (beat_ > dram_timing::kBurstSize) ? beat_ / dram_timing::kBurstSize : 1;
    c.data_rate = mem_clock_ & 0xffff;
    c.core_clock = mem_clock_ >> 16;
    c.latency = mem_latency_;
    c.queue = mem_queue_ & 0xffff;
    c.read_slots = 32;
    c.write_slots = 16;
    for (auto& a : axi_) {
      a.mem = std::make_unique<DramBankAxi>(c);
      a.in = DramBankAxi::Inputs();
      a.wr_addr.clear();
      a.latency = 0;
      a.rd_data.assign(c.read_slots, std::vector<uint8_t>(beat_));
    }
    mem_error_ = false;
    uint8_t* st = eng_.top();
    for (auto& a : axi_) this->axi_drive(st, a);
  }

  uint64_t channel_addr(uint64_t addr) const {
    return ((addr / beat_) >> FSCPU_MEM_CHANNEL_SHIFT) * beat_;
  }

  void axi_drive(uint8_t* st, axi_port_t& a) {
    auto& m = *a.mem;
    put(st, a.arready, m.ar_ready());
    put(st, a.awready, m.aw_ready());
    put(st, a.wready, m.w_ready());
    put(st, a.rvalid, m.r_valid());
    put(st, a.rresp, 0);
    if (m.r_valid()) {
      put(st, a.rid, m.r_id());
      put(st, a.rlast, 1);
      memcpy(st + a.rdata.off, a.rd_data[m.r_slot()].data(), beat_);
    }
    put(st, a.bvalid, m.b_valid());
    put(st, a.bresp, 0);
    if (m.b_valid()) put(st, a.bid, m.b_id());
  }

  // Before the clock edge: each port's requests, the accepted ones performed on memory.
  void axi_sample(uint8_t* st, axi_port_t& a) {
    auto& m = *a.mem;
    auto& in = a.in;
    in.ar_valid = get(st, a.arvalid);
    in.ar_id = uint32_t(get(st, a.arid));
    in.ar_len = uint32_t(get(st, a.arlen));
    in.ar_addr = channel_addr(get(st, a.araddr));
    in.aw_valid = get(st, a.awvalid);
    in.aw_id = uint32_t(get(st, a.awid));
    in.aw_len = uint32_t(get(st, a.awlen));
    in.aw_addr = channel_addr(get(st, a.awaddr));
    in.w_valid = get(st, a.wvalid);
    in.w_last = get(st, a.wlast);
    in.r_ready = get(st, a.rready);
    in.b_ready = get(st, a.bready);
    if ((in.ar_valid && in.ar_len != 0) || (in.aw_valid && in.aw_len != 0))
      mem_error_ = true; // the memory model takes single-beat transactions only
    if (in.aw_valid && m.aw_ready())
      a.wr_addr.push_back(get(st, a.awaddr));
    if (in.w_valid && m.w_ready() && !a.wr_addr.empty()) {
      ram_.write_strobed(mem_base_ + a.wr_addr.front(), st + a.wdata.off, beat_, st + a.wstrb.off);
      a.wr_addr.pop_front();
    }
    if (in.ar_valid && m.ar_ready()) {
      ram_.read(mem_base_ + get(st, a.araddr), a.rd_data.at(m.ar_slot(in.r_ready)).data(), beat_);
      a.latency -= int64_t(cycles_);
    }
    if (in.r_ready && m.r_valid())
      a.latency += int64_t(cycles_);
  }

  // A port's counters, as the memory endpoint's FOLDSIM_REG_MEM_STATS.
  uint64_t mem_stat(uint32_t p, uint32_t i) const {
    const auto& a = axi_[p];
    const auto& s = a.mem->model().stats();
    switch (i) {
    case FOLDSIM_MEM_STAT_READS: return s.reads;
    case FOLDSIM_MEM_STAT_WRITES: return s.writes;
    case FOLDSIM_MEM_STAT_HITS: return s.hits;
    case FOLDSIM_MEM_STAT_MISSES: return s.misses;
    case FOLDSIM_MEM_STAT_CONFLICTS: return s.conflicts;
    case FOLDSIM_MEM_STAT_LATENCY: return uint64_t(a.latency);
    case FOLDSIM_MEM_STAT_REFRESHES: return s.refreshes;
    case FOLDSIM_MEM_STAT_FULL: return a.mem->full_cycles();
    default: return 0;
    }
  }

  void cycle() {
    // the next command: on the first cycle the platform is idle, a reset at once
    if (cur_.op == FOLDSIM_CMD_NONE && reset_count_ == 0 && !queue_.empty()
        && (queue_.front().op == FOLDSIM_CMD_RESET || this->idle())) {
      cur_ = queue_.front();
      queue_.pop_front();
      if (cur_.op == FOLDSIM_CMD_RESET) reset_hold_ = std::max<uint32_t>(cur_.data, 1);
    }
    uint8_t* st = eng_.top();
    const bool in_reset = reset_count_ != 0 || cur_.op == FOLDSIM_CMD_RESET;
    const bool dcr = !in_reset && (cur_.op == FOLDSIM_CMD_DCR_WRITE || cur_.op == FOLDSIM_CMD_DCR_READ);
    const bool start = !in_reset && cur_.op == FOLDSIM_CMD_START;
    put(st, reset_, in_reset);
    put(st, dcr_valid_, dcr);
    put(st, dcr_rw_, cur_.op == FOLDSIM_CMD_DCR_WRITE);
    put(st, dcr_addr_, cur_.addr);
    put(st, dcr_data_, cur_.data);
    put(st, start_, start);

    eng_.settle();

    if (dcr && cur_.op == FOLDSIM_CMD_DCR_READ) rsp_pending_ = true;
    if (get(st, rsp_valid_)) {
      rsp_ready_ = true;
      rsp_pending_ = false;
      rsp_data_v_ = uint32_t(get(st, rsp_data_));
    }
    const bool busy = get(st, busy_);
    if (!in_reset) {
      for (auto& a : axi_) this->axi_sample(st, a);
    }

    eng_.edge();

    if (in_reset) {
      // the memory endpoint resets its side of the port with the target
      if (reset_count_ <= 1) this->mem_reset();
    } else {
      for (auto& a : axi_) { a.mem->step(a.in); this->axi_drive(st, a); }
      if (post_reset_ != 0) --post_reset_;
    }
    target_busy_ = busy;
    if (start) {
      start_pending_ = true;
      start_wait_ = 0xffff;
    } else if (start_pending_) {
      if (busy || start_wait_ == 0) start_pending_ = false;
      --start_wait_;
    }

    // the command retires: a reset after its cycles, the target then running as many before its
    // busy counts; any other command after its one cycle
    if (cur_.op == FOLDSIM_CMD_RESET) mem_refresh_ = cur_.addr & 3;
    const uint32_t reset_next = reset_count_ != 0 ? reset_count_ - 1
                              : (cur_.op == FOLDSIM_CMD_RESET && cur_.data > 1) ? cur_.data - 1 : 0;
    const bool reset_last = reset_count_ != 0 ? reset_count_ == 1
                          : !(cur_.op == FOLDSIM_CMD_RESET && cur_.data > 1);
    reset_count_ = reset_next;
    if (in_reset) {
      start_pending_ = false;
      rsp_pending_ = false;
      if (reset_last) post_reset_ = reset_hold_;
    }
    if (reset_last) cur_ = {FOLDSIM_CMD_NONE, cur_.addr, cur_.data};
    ++cycles_;
  }

  void run(uint64_t n) {
    if (!run_) return;
    const auto t = std::chrono::steady_clock::now();
    for (uint64_t i = 0; i < n && this->busy(); ++i) this->cycle();
    run_s_ += std::chrono::duration<double>(std::chrono::steady_clock::now() - t).count();
  }

  fscpu_engine eng_;
  memory_t ram_;
  std::vector<axi_port_t> axi_;
  uint32_t beat_ = 64;
  port_t reset_, start_, busy_, dcr_valid_, dcr_rw_, dcr_addr_, dcr_data_, rsp_valid_, rsp_data_;

  // the control endpoint
  std::deque<cmd_t> queue_;
  cmd_t cur_{FOLDSIM_CMD_NONE, 0, 0};
  uint32_t reset_count_ = kResetCycles;
  uint32_t reset_hold_ = kResetCycles;  // the cycles the last reset held the target
  uint32_t post_reset_ = 0;             // the cycles out of reset before the target's busy counts
  uint32_t cmd_addr_ = 0, cmd_data_ = 0;
  uint32_t run_ = 1;
  bool start_pending_ = false, target_busy_ = false, rsp_ready_ = false, rsp_pending_ = false, mem_error_ = false;
  uint16_t start_wait_ = 0;
  uint32_t rsp_data_v_ = 0;
  uint64_t cycles_ = 0;

  // the memory endpoints' settings (foldsim_ctrl's reset values)
  uint64_t mem_base_ = 0x4000000000ull;
  uint32_t mem_clock_ = 400u | (800u << 16) ;
  uint32_t mem_latency_ = 0, mem_queue_ = (32u << 24) | (32u << 16), mem_geom_ = 0x1000 | (2 << 10) | (5 << 6) | (2 << 4) | (2 << 2) | 1;
  uint32_t mem_wmark_ = (7u << 8) | 26u, mem_refi_ = 0, mem_rfc_ = 0, mem_refresh_ = 0;
  uint32_t mem_t_[kMemTimings];

  const uint64_t mmio_cycles_;
  const bool stats_;
  double run_s_ = 0;
  std::chrono::steady_clock::time_point t0_;
};

constexpr uint32_t foldsim_emul::Impl::kMemTReset[];

foldsim_emul::foldsim_emul() : impl_(new Impl()) {}
foldsim_emul::~foldsim_emul() { delete impl_; }
int foldsim_emul::init() { return 0; }
int foldsim_emul::reg_write(uint32_t offset, uint32_t value) { return impl_->reg_write(offset, value); }
int foldsim_emul::reg_read(uint32_t offset, uint32_t* value) { return impl_->reg_read(offset, value); }
int foldsim_emul::mem_write(uint64_t addr, const void* data, uint64_t size) { return impl_->mem_write(addr, data, size); }
int foldsim_emul::mem_read(uint64_t addr, void* data, uint64_t size) { return impl_->mem_read(addr, data, size); }
