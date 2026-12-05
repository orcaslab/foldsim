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

#include "foldsim_emul.h"

#include "Vfoldsim_afu.h"
#include "Vfoldsim_afu___024root.h"
#include "verilated.h"
#ifdef VM_TRACE
#include "verilated_vcd_c.h"
#endif

#include <array>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <type_traits>
#include <unordered_map>
#include <vector>

using namespace foldsim;

double sc_time_stamp() { return 0; }

namespace {

uint64_t env_or(const char* name, uint64_t value) {
  const char* s = getenv(name);
  return (s != nullptr && s[0] != '\0') ? strtoull(s, nullptr, 0) : value;
}

constexpr uint64_t kPage = 4096;
constexpr uint32_t kBeat = 64;

#ifndef FOLDSIM_MEM_MASTERS
#error "FOLDSIM_MEM_MASTERS comes from the generated foldsim_kernel.vh"
#endif
// The memory ports' masters (FOLDSIM_MEM_MASTERS: one per port, one where the
// simulator folds them). The virtual memories' controllers (FOLDSIM_VMEM_COUNT of the generated
// foldsim_sim.vh, or its FOLDSIM_VMEM_GROUPS where memories share them: the
// Makefile passes the smaller), each with a master after the memory ports', or sharing
// FOLDSIM_VMEM_MASTERS of them (foldsim_kernel.vh; 0: the memory ports').
#ifndef FOLDSIM_VMEM_COUNT
#define FOLDSIM_VMEM_COUNT 0
#endif
#ifndef FOLDSIM_VMEM_MASTERS
#define FOLDSIM_VMEM_MASTERS FOLDSIM_VMEM_COUNT
#endif
// C6: the profile stream's ring (foldsim --profile-ring) on a master after every other.
#ifndef FOLDSIM_PROF_RING_MASTERS
#define FOLDSIM_PROF_RING_MASTERS 0
#endif
#define FOLDSIM_AXI_PORTS (FOLDSIM_MEM_MASTERS + FOLDSIM_VMEM_MASTERS + FOLDSIM_PROF_RING_MASTERS)
static_assert(FOLDSIM_MEM_MASTERS >= 1 && FOLDSIM_MEM_MASTERS <= 32, "the kernel has 1 to 32 memory-port masters");
static_assert(FOLDSIM_AXI_PORTS <= 32, "the kernel has at most 32 device-memory masters");

// Device memory: sparse, zero where never written.
class memory_t {
public:
  void write(uint64_t addr, const uint8_t* data, uint64_t size, const uint8_t* strobe = nullptr) {
    for (uint64_t i = 0; i < size; ++i) {
      if (strobe == nullptr || strobe[i])
        page(addr + i)[(addr + i) % kPage] = data[i];
    }
  }
  void read(uint64_t addr, uint8_t* data, uint64_t size) {
    for (uint64_t i = 0; i < size; ++i) {
      auto it = pages_.find((addr + i) / kPage);
      data[i] = (it == pages_.end()) ? 0 : it->second[(addr + i) % kPage];
    }
  }

private:
  std::array<uint8_t, kPage>& page(uint64_t addr) {
    auto& p = pages_[addr / kPage];
    return p;
  }
  std::unordered_map<uint64_t, std::array<uint8_t, kPage>> pages_;
};

} // namespace

class foldsim_emul::Impl {
public:
  Impl()
      : mem_latency_(env_or("FOLDSIM_EMUL_MEM_LATENCY", 100)),
        mmio_cycles_(env_or("FOLDSIM_EMUL_MMIO_CYCLES", 250)),
        stall_(env_or("FOLDSIM_EMUL_STALL", 0)),
        stall_from_(env_or("FOLDSIM_EMUL_STALL_FROM", 0)),
        jitter_(env_or("FOLDSIM_EMUL_MEM_JITTER", 0)),
        id_serial_(env_or("FOLDSIM_EMUL_ID_SERIAL", 0)),
        max_reads_(env_or("FOLDSIM_EMUL_MAX_READS", 0)),
        rng_(env_or("FOLDSIM_EMUL_SEED", 1) | 1) {}

  ~Impl() {
    // What the virtual memories' controllers asked of device memory.
    for (int k = FOLDSIM_MEM_MASTERS; k < FOLDSIM_AXI_PORTS; ++k) {
      const auto& p = ports_[k];
      fprintf(stderr, "[foldsim] vmem %d%s (master %d): %lu reads, %lu writes; %lu beats read, %lu written\n",
              k - FOLDSIM_MEM_MASTERS, FOLDSIM_VMEM_MASTERS < FOLDSIM_VMEM_COUNT ? " and its sharers" : "", k,
              (unsigned long)p.n_ar, (unsigned long)p.n_aw, (unsigned long)p.n_r, (unsigned long)p.n_w);
    }
#ifdef VM_TRACE
    if (vcd_)
      vcd_->close();
#endif
    if (top_)
      top_->final();
    if (trace_ != nullptr)
      fclose(trace_);
    if (axi_trace_ != nullptr)
      fclose(axi_trace_);
    if (reg_trace_ != nullptr)
      fclose(reg_trace_);
  }

  int init() {
    // FOLDSIM_EMUL_TRACE=<file>: which classes finish a thread, each kernel
    // cycle, one byte per cycle of up to 8 classes.
    if (const char* path = getenv("FOLDSIM_EMUL_TRACE"))
      trace_ = fopen(path, "wb");
    // FOLDSIM_EMUL_AXI_TRACE=<file>: the kernel's memory port, one line per
    // request and response.
    if (const char* path = getenv("FOLDSIM_EMUL_AXI_TRACE"))
      axi_trace_ = fopen(path, "w");
    // FOLDSIM_EMUL_REG_TRACE=<file>: every register access of the host.
    if (const char* path = getenv("FOLDSIM_EMUL_REG_TRACE"))
      reg_trace_ = fopen(path, "w");
    context_ = std::make_unique<VerilatedContext>();
    top_ = std::make_unique<Vfoldsim_afu>(context_.get());
    bind_ports();
#ifdef VM_TRACE
    // FOLDSIM_EMUL_VCD=<file>: a waveform of the kernel, in a build with --trace,
    // from kernel cycle FOLDSIM_EMUL_VCD_FROM on, FOLDSIM_EMUL_VCD_DEPTH levels
    // of hierarchy deep (2: the kernel's channels).
    vcd_from_ = env_or("FOLDSIM_EMUL_VCD_FROM", 0);
    if (const char* path = getenv("FOLDSIM_EMUL_VCD")) {
      context_->traceEverOn(true);
      vcd_ = std::make_unique<VerilatedVcdC>();
      top_->trace(vcd_.get(), int(env_or("FOLDSIM_EMUL_VCD_DEPTH", 99)));
      vcd_->open(path);
    }
#endif
    return reset();
  }

  int reset_locked() {
    std::lock_guard<std::mutex> lock(mutex_);
    return reset();
  }

  // The kernel's reset (ap_rst_n), 16 kernel cycles, as at init.
  int reset() {
    top_->ap_rst_n = 0;
    idle_master();
    for (int i = 0; i < 16; ++i)
      tick();
    top_->ap_rst_n = 1;
    tick();
    return 0;
  }

  int reg_write(uint32_t offset, uint32_t value) {
    std::lock_guard<std::mutex> lock(mutex_);
    run(mmio_cycles_);
    top_->s_axi_control_awvalid = 1;
    top_->s_axi_control_awaddr = offset;
    top_->s_axi_control_wvalid = 1;
    top_->s_axi_control_wdata = value;
    top_->s_axi_control_wstrb = 0xf;
    top_->s_axi_control_bready = 1;
    bool aw = false, w = false, b = false;
    for (int i = 0; i < 1000 && !b; ++i) {
      top_->ap_clk = 0;
      top_->eval();
      bool aw_fire = top_->s_axi_control_awvalid && top_->s_axi_control_awready;
      bool w_fire = top_->s_axi_control_wvalid && top_->s_axi_control_wready;
      b = top_->s_axi_control_bvalid;
      edge();
      aw |= aw_fire;
      w |= w_fire;
      top_->s_axi_control_awvalid = !aw;
      top_->s_axi_control_wvalid = !w;
    }
    top_->s_axi_control_bready = 0;
    if (reg_trace_ != nullptr)
      fprintf(reg_trace_, "%lu W %03x %08x\n", (unsigned long)cycle_, offset, value);
    return b ? 0 : -1;
  }

  int reg_read(uint32_t offset, uint32_t* value) {
    std::lock_guard<std::mutex> lock(mutex_);
    run(mmio_cycles_);
    top_->s_axi_control_arvalid = 1;
    top_->s_axi_control_araddr = offset;
    top_->s_axi_control_rready = 1;
    bool r = false;
    for (int i = 0; i < 1000 && !r; ++i) {
      top_->ap_clk = 0;
      top_->eval();
      bool ar_fire = top_->s_axi_control_arvalid && top_->s_axi_control_arready;
      r = top_->s_axi_control_rvalid;
      if (r)
        *value = top_->s_axi_control_rdata;
      edge();
      if (ar_fire)
        top_->s_axi_control_arvalid = 0;
    }
    top_->s_axi_control_rready = 0;
    if (reg_trace_ != nullptr)
      fprintf(reg_trace_, "%lu R %03x %08x\n", (unsigned long)cycle_, offset, *value);
    return r ? 0 : -1;
  }

  int mem_write(uint64_t addr, const void* data, uint64_t size) {
    std::lock_guard<std::mutex> lock(mutex_);
    memory_.write(addr, static_cast<const uint8_t*>(data), size);
    return 0;
  }

  int mem_read(uint64_t addr, void* data, uint64_t size) {
    std::lock_guard<std::mutex> lock(mutex_);
    memory_.read(addr, static_cast<uint8_t*>(data), size);
    return 0;
  }

private:
  using id_t = std::remove_reference_t<decltype(Vfoldsim_afu::m_axi_mem_0_rid)>;

  // A read's beat, with the data memory held when it took the request: a
  // write that comes after it is not in its response.
  struct request_t {
    uint64_t at;
    std::array<uint8_t, kBeat> data;
    id_t id;
    bool last;
  };

  // A write burst, and the beats of it written so far.
  struct burst_t {
    uint64_t addr;
    uint32_t beats, done;
    id_t id;
  };

  struct response_t {
    uint64_t at;
    id_t id;
    // (Stressed memory: the burst's beats, applied at its B.)
    std::vector<std::pair<uint64_t, std::array<uint8_t, 2 * kBeat>>> beats;
  };

  // One of the kernel's device-memory masters: its signals, and what memory
  // has in flight on it.
  struct port_t {
    CData *awvalid, *awready, *wvalid, *wready, *arvalid, *arready;
    CData *rvalid, *rready, *rlast, *rresp, *bvalid, *bready, *bresp;
    CData *awlen, *arlen;
    id_t *rid, *bid, *awid, *arid;
    QData *awaddr, *araddr, *wstrb;
    VlWide<16> *wdata, *rdata;
    std::deque<request_t> reads;
    std::deque<burst_t> aw;
    std::deque<std::array<uint8_t, 2 * kBeat>> w;
    std::deque<response_t> writes;
    uint64_t n_ar = 0, n_aw = 0, n_r = 0, n_w = 0;
    bool r_up = false, b_up = false;   // R / B valid raised and not yet taken
    uint64_t r_bursts = 0;             // read bursts owed (their last beat not taken)
    // (Stressed memory: the beats of the write burst being received.)
    std::vector<std::pair<uint64_t, std::array<uint8_t, 2 * kBeat>>> pend;
  };

#define FOLDSIM_PORT(i)                                                                     \
  {                                                                                         \
    port_t& p = ports_[i];                                                                  \
    p.awvalid = &top_->m_axi_mem_##i##_awvalid; p.awready = &top_->m_axi_mem_##i##_awready; \
    p.wvalid = &top_->m_axi_mem_##i##_wvalid;   p.wready = &top_->m_axi_mem_##i##_wready;   \
    p.arvalid = &top_->m_axi_mem_##i##_arvalid; p.arready = &top_->m_axi_mem_##i##_arready; \
    p.rvalid = &top_->m_axi_mem_##i##_rvalid;   p.rready = &top_->m_axi_mem_##i##_rready;   \
    p.rlast = &top_->m_axi_mem_##i##_rlast;     p.rid = &top_->m_axi_mem_##i##_rid;         \
    p.rresp = &top_->m_axi_mem_##i##_rresp;     p.bvalid = &top_->m_axi_mem_##i##_bvalid;   \
    p.bready = &top_->m_axi_mem_##i##_bready;   p.bid = &top_->m_axi_mem_##i##_bid;         \
    p.bresp = &top_->m_axi_mem_##i##_bresp;     p.awaddr = &top_->m_axi_mem_##i##_awaddr;   \
    p.araddr = &top_->m_axi_mem_##i##_araddr;   p.wstrb = &top_->m_axi_mem_##i##_wstrb;     \
    p.wdata = &top_->m_axi_mem_##i##_wdata;     p.rdata = &top_->m_axi_mem_##i##_rdata;     \
    p.awlen = &top_->m_axi_mem_##i##_awlen;     p.arlen = &top_->m_axi_mem_##i##_arlen;     \
    p.awid = &top_->m_axi_mem_##i##_awid;       p.arid = &top_->m_axi_mem_##i##_arid;       \
  }

  // The masters, memory ports' then virtual memories', by index.
  void bind_ports() {
    FOLDSIM_PORT(0)
#if FOLDSIM_AXI_PORTS > 1
    FOLDSIM_PORT(1)
#endif
#if FOLDSIM_AXI_PORTS > 2
    FOLDSIM_PORT(2)
#endif
#if FOLDSIM_AXI_PORTS > 3
    FOLDSIM_PORT(3)
#endif
#if FOLDSIM_AXI_PORTS > 4
    FOLDSIM_PORT(4)
#endif
#if FOLDSIM_AXI_PORTS > 5
    FOLDSIM_PORT(5)
#endif
#if FOLDSIM_AXI_PORTS > 6
    FOLDSIM_PORT(6)
#endif
#if FOLDSIM_AXI_PORTS > 7
    FOLDSIM_PORT(7)
#endif
#if FOLDSIM_AXI_PORTS > 8
    FOLDSIM_PORT(8)
#endif
#if FOLDSIM_AXI_PORTS > 9
    FOLDSIM_PORT(9)
#endif
#if FOLDSIM_AXI_PORTS > 10
    FOLDSIM_PORT(10)
#endif
#if FOLDSIM_AXI_PORTS > 11
    FOLDSIM_PORT(11)
#endif
#if FOLDSIM_AXI_PORTS > 12
    FOLDSIM_PORT(12)
#endif
#if FOLDSIM_AXI_PORTS > 13
    FOLDSIM_PORT(13)
#endif
#if FOLDSIM_AXI_PORTS > 14
    FOLDSIM_PORT(14)
#endif
#if FOLDSIM_AXI_PORTS > 15
    FOLDSIM_PORT(15)
#endif
#if FOLDSIM_AXI_PORTS > 16
    FOLDSIM_PORT(16)
#endif
#if FOLDSIM_AXI_PORTS > 17
    FOLDSIM_PORT(17)
#endif
#if FOLDSIM_AXI_PORTS > 18
    FOLDSIM_PORT(18)
#endif
#if FOLDSIM_AXI_PORTS > 19
    FOLDSIM_PORT(19)
#endif
#if FOLDSIM_AXI_PORTS > 20
    FOLDSIM_PORT(20)
#endif
#if FOLDSIM_AXI_PORTS > 21
    FOLDSIM_PORT(21)
#endif
#if FOLDSIM_AXI_PORTS > 22
    FOLDSIM_PORT(22)
#endif
#if FOLDSIM_AXI_PORTS > 23
    FOLDSIM_PORT(23)
#endif
#if FOLDSIM_AXI_PORTS > 24
    FOLDSIM_PORT(24)
#endif
#if FOLDSIM_AXI_PORTS > 25
    FOLDSIM_PORT(25)
#endif
#if FOLDSIM_AXI_PORTS > 26
    FOLDSIM_PORT(26)
#endif
#if FOLDSIM_AXI_PORTS > 27
    FOLDSIM_PORT(27)
#endif
#if FOLDSIM_AXI_PORTS > 28
    FOLDSIM_PORT(28)
#endif
#if FOLDSIM_AXI_PORTS > 29
    FOLDSIM_PORT(29)
#endif
#if FOLDSIM_AXI_PORTS > 30
    FOLDSIM_PORT(30)
#endif
#if FOLDSIM_AXI_PORTS > 31
    FOLDSIM_PORT(31)
#endif
  }
#undef FOLDSIM_PORT

  void idle_master() {
    top_->s_axi_control_awvalid = 0;
    top_->s_axi_control_wvalid = 0;
    top_->s_axi_control_bready = 0;
    top_->s_axi_control_arvalid = 0;
    top_->s_axi_control_rready = 0;
  }

  void run(uint64_t cycles) {
    for (uint64_t i = 0; i < cycles; ++i)
      tick();
  }

  void tick() {
    top_->ap_clk = 0;
    top_->eval();
    edge();
  }

  // The memory's side of the kernel's AXI4 ports: every request accepted, and
  // answered in order on its port once its latency has passed, with its id; a
  // burst's beats back to back, the last with rlast, and one B after a write
  // burst's last beat.
  //
  // Stressed memory (FOLDSIM_EMUL_STALL=<percent>, FOLDSIM_EMUL_MEM_JITTER=<cycles>,
  // on masters FOLDSIM_EMUL_STALL_FROM and up, seed FOLDSIM_EMUL_SEED): as an
  // AXI4 slave may, AWREADY, WREADY and ARREADY low at random, a read's beats and
  // a write's B raised only at random once due (and held, as AXI requires, until
  // taken), each answer up to JITTER cycles later than the latency (in order per
  // port); a write reaches memory only at its B, a read takes memory as its AR is
  // taken. A design that relies on a memory faster, readier or more eager than
  // AXI promises shows it here.
  // An interconnect without ids in front of memory (FOLDSIM_EMUL_ID_SERIAL=1:
  // the U55C's, each master's SmartConnect into an HBM port of id width 0): an
  // AR of another id than the reads still owed waits until they are answered.
  // FOLDSIM_EMUL_MAX_READS=<n>: at most n read bursts owed on a port.
  bool ar_held(int k) const {
    const auto& p = ports_[k];
    return (id_serial_ != 0 && !p.reads.empty() && p.reads.back().id != *p.arid)
        || (max_reads_ != 0 && p.r_bursts >= max_reads_);
  }
  bool stressed(int k) const { return (stall_ != 0 || jitter_ != 0) && uint64_t(k) >= stall_from_; }
  bool coin(int k) {
    if (!stressed(k) || stall_ == 0)
      return true;
    rng_ ^= rng_ << 13; rng_ ^= rng_ >> 7; rng_ ^= rng_ << 17;
    return (rng_ % 100) >= stall_;
  }
  uint64_t due(int k, const uint64_t last) {
    uint64_t at = cycle_ + mem_latency_;
    if (stressed(k) && jitter_ != 0) {
      rng_ ^= rng_ << 13; rng_ ^= rng_ >> 7; rng_ ^= rng_ << 17;
      at += rng_ % (jitter_ + 1);
    }
    return at < last ? last : at;
  }
  void drive_memory() {
    for (int k = 0; k < FOLDSIM_AXI_PORTS; ++k) {
      auto& p = ports_[k];
      *p.awready = coin(k);
      *p.wready = coin(k);
      *p.arready = coin(k) && !ar_held(k);
      const bool r = p.r_up || (!p.reads.empty() && p.reads.front().at <= cycle_ && coin(k));
      p.r_up = r;
      *p.rvalid = r;
      if (r)
        std::memcpy(p.rdata->data(), p.reads.front().data.data(), kBeat);
      *p.rlast = r ? p.reads.front().last : 1;
      *p.rid = r ? p.reads.front().id : 0;
      *p.rresp = 0;
      const bool b = p.b_up || (!p.writes.empty() && p.writes.front().at <= cycle_ && coin(k));
      p.b_up = b;
      *p.bvalid = b;
      *p.bid = b ? p.writes.front().id : 0;
      *p.bresp = 0;
    }
  }

  // What a port did on the edge, as the kernel offered it before the edge.
  struct sample_t {
    bool ar, aw, w, r_fire, b_fire;
    uint64_t araddr, awaddr;
    uint32_t arlen, awlen;
    id_t arid, awid;
    uint8_t wdata[kBeat], strobe[kBeat];
  };

  // The rising edge: the handshakes as the kernel saw them before it, then
  // the edge itself.
  void edge() {
    drive_memory();
    top_->eval();
    std::array<sample_t, FOLDSIM_AXI_PORTS> smp;
    for (int k = 0; k < FOLDSIM_AXI_PORTS; ++k) {
      auto& p = ports_[k];
      auto& x = smp[k];
      x.ar = *p.arvalid && *p.arready;
      x.araddr = *p.araddr;
      x.arlen = *p.arlen;
      x.arid = *p.arid;
      x.aw = *p.awvalid && *p.awready;
      x.awaddr = *p.awaddr;
      x.awlen = *p.awlen;
      x.awid = *p.awid;
      x.w = *p.wvalid && *p.wready;
      if (x.w) {
        std::memcpy(x.wdata, p.wdata->data(), kBeat);
        uint64_t s = *p.wstrb;
        for (uint32_t i = 0; i < kBeat; ++i)
          x.strobe[i] = (s >> i) & 1;
      }
      x.r_fire = *p.rvalid && *p.rready;
      x.b_fire = *p.bvalid && *p.bready;
    }

    if (trace_ != nullptr)
      fputc(top_->rootp->foldsim_afu__DOT__profile_finish & 0xff, trace_);
    top_->ap_clk = 1;
    top_->eval();
#ifdef VM_TRACE
    if (vcd_ && cycle_ >= vcd_from_)
      vcd_->dump(cycle_);
#endif
    ++cycle_;

    // Each block of the target's memory belongs to one port, and each
    // virtual memory's region to its controller's, so the order the ports
    // are served in is not visible.
    for (int k = 0; k < FOLDSIM_AXI_PORTS; ++k) {
      auto& p = ports_[k];
      const auto& x = smp[k];
      if (axi_trace_ != nullptr) {
        // Port 0's lines keep the single-port format.
        const std::string tag = (k == 0) ? "" : std::to_string(k) + ":";
        if (x.ar)
          fprintf(axi_trace_, "%lu %sAR %lx\n", (unsigned long)cycle_, tag.c_str(), (unsigned long)x.araddr);
        if (x.aw)
          fprintf(axi_trace_, "%lu %sAW %lx\n", (unsigned long)cycle_, tag.c_str(), (unsigned long)x.awaddr);
        if (x.w)
          fprintf(axi_trace_, "%lu %sW\n", (unsigned long)cycle_, tag.c_str());
        if (x.r_fire)
          fprintf(axi_trace_, "%lu %sR\n", (unsigned long)cycle_, tag.c_str());
        if (x.b_fire)
          fprintf(axi_trace_, "%lu %sB\n", (unsigned long)cycle_, tag.c_str());
      }
      if (x.ar) {
        ++p.n_ar;
        ++p.r_bursts;
        for (uint32_t i = 0; i <= x.arlen; ++i) {
          request_t req;
          req.at = due(k, p.reads.empty() ? 0 : p.reads.back().at);
          memory_.read(x.araddr + uint64_t(i) * kBeat, req.data.data(), kBeat);
          req.id = x.arid;
          req.last = (i == x.arlen);
          p.reads.push_back(req);
        }
      }
      if (x.r_fire) {
        ++p.n_r;
        if (p.reads.front().last)
          --p.r_bursts;
        p.reads.pop_front();
        p.r_up = false;
      }
      if (x.aw) {
        ++p.n_aw;
        p.aw.push_back({x.awaddr, x.awlen + 1, 0, x.awid});
      }
      if (x.w) {
        ++p.n_w;
        std::array<uint8_t, 2 * kBeat> beat;
        std::memcpy(beat.data(), x.wdata, kBeat);
        std::memcpy(beat.data() + kBeat, x.strobe, kBeat);
        p.w.push_back(beat);
      }
      while (!p.aw.empty() && !p.w.empty()) {
        auto& a = p.aw.front();
        if (stressed(k))
          p.pend.emplace_back(a.addr + uint64_t(a.done) * kBeat, p.w.front());
        else
          memory_.write(a.addr + uint64_t(a.done) * kBeat, p.w.front().data(), kBeat, p.w.front().data() + kBeat);
        p.w.pop_front();
        if (++a.done == a.beats) {
          p.writes.push_back({due(k, p.writes.empty() ? 0 : p.writes.back().at), a.id, std::move(p.pend)});
          p.pend.clear();
          p.aw.pop_front();
        }
      }
      if (x.b_fire) {
        for (const auto& bt : p.writes.front().beats)
          memory_.write(bt.first, bt.second.data(), kBeat, bt.second.data() + kBeat);
        p.writes.pop_front();
        p.b_up = false;
      }
    }
  }

  std::unique_ptr<VerilatedContext> context_;
  std::unique_ptr<Vfoldsim_afu> top_;
#ifdef VM_TRACE
  std::unique_ptr<VerilatedVcdC> vcd_;
  uint64_t vcd_from_ = 0;
#endif
  std::mutex mutex_;
  memory_t memory_;
  uint64_t cycle_ = 0;
  uint64_t mem_latency_, mmio_cycles_;
  uint64_t stall_, stall_from_, jitter_, id_serial_, max_reads_, rng_;
  FILE* trace_ = nullptr;
  FILE* axi_trace_ = nullptr;
  FILE* reg_trace_ = nullptr;
  std::array<port_t, FOLDSIM_AXI_PORTS> ports_;
};

foldsim_emul::foldsim_emul() : impl_(new Impl()) {}

foldsim_emul::~foldsim_emul() { delete impl_; }

int foldsim_emul::init() { return impl_->init(); }

int foldsim_emul::reset() { return impl_->reset_locked(); }

int foldsim_emul::reg_write(uint32_t offset, uint32_t value) {
  return impl_->reg_write(offset, value);
}

int foldsim_emul::reg_read(uint32_t offset, uint32_t* value) {
  return impl_->reg_read(offset, value);
}

int foldsim_emul::mem_write(uint64_t addr, const void* data, uint64_t size) {
  return impl_->mem_write(addr, data, size);
}

int foldsim_emul::mem_read(uint64_t addr, void* data, uint64_t size) {
  return impl_->mem_read(addr, data, size);
}
