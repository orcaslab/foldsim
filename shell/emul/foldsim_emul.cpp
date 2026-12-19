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
// The kernel cycles a register access may take: a target-port access (FOLDSIM_REG_TGT_BASE up) lasts target cycles,
// and the kernel answers any access by its own timeout (foldsim_afu_reset CTL_TIMEOUT) well before this.
constexpr int kRegCycles = 1 << 20;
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
// The direct HBM masters m_axi_hbm_<p> (FOLDSIM_HBM_MASTERS of the generated foldsim_kernel.vh: the direct
// static ports' and the virtual memories' lanes), 256 bits in their own clock hbm_clk (FOLDSIM_HBM_MHZ against the
// kernel's FOLDSIM_KERNEL_MHZ).
#ifndef FOLDSIM_HBM_MASTERS
#define FOLDSIM_HBM_MASTERS 0
#endif
// FOLDSIM_HBM_KCLK: those masters are in the kernel's clock instead (256 bits, or 512 with FOLDSIM_HBM_KCLK_512).
#if FOLDSIM_HBM_MASTERS > 0 && !defined(FOLDSIM_HBM_KCLK) && !(defined(FOLDSIM_HBM_MHZ) && defined(FOLDSIM_KERNEL_MHZ))
#error "direct HBM masters: FOLDSIM_HBM_MHZ and FOLDSIM_KERNEL_MHZ give their clock against the kernel's"
#endif
static_assert(FOLDSIM_HBM_MASTERS >= 0 && FOLDSIM_HBM_MASTERS <= 64, "the kernel has at most 64 direct HBM masters");
static_assert(FOLDSIM_MEM_MASTERS >= 1 && FOLDSIM_MEM_MASTERS <= 32, "the kernel has 1 to 32 memory-port masters");
static_assert(FOLDSIM_AXI_PORTS <= 32, "the kernel has at most 32 device-memory masters");
// The target's host-memory master's (FOLDSIM_HOST_PORT of the generated foldsim_kernel.vh: the kernel's m_axi_host,
// foldsim_hmem), served after the device-memory masters from this process's memory: its addresses are the host's
// pointers, as a card's slave bridge gives a kernel the host's buffers.
#ifdef FOLDSIM_HOST_PORT
#define FOLDSIM_HOST_PORTS 1
#else
#define FOLDSIM_HOST_PORTS 0
#endif
#define FOLDSIM_EMUL_PORTS (FOLDSIM_AXI_PORTS + FOLDSIM_HOST_PORTS)

// Device memory: sparse, zero where never written.
// (garbage: a byte never written reads as a hash of its address, not zero: HBM
// that nothing clears, as the direct masters' apertures on the card; with
// FOLDSIM_EMUL_MEM_GARBAGE=1 all of device memory, for the masters m_axi_mem_<i>
// and the host too: only what the host or the kernel wrote is defined, as on a
// card whose memory holds earlier runs' rows wherever the host did not clear,
// such as behind a master's window.)
class memory_t {
public:
  void write(uint64_t addr, const uint8_t* data, uint64_t size, const uint8_t* strobe = nullptr, bool garbage = false) {
    for (uint64_t i = 0; i < size; ++i) {
      if (strobe == nullptr || strobe[i])
        page(addr + i, garbage)[(addr + i) % kPage] = data[i];
    }
  }
  void read(uint64_t addr, uint8_t* data, uint64_t size, bool garbage = false) {
    for (uint64_t i = 0; i < size; ++i) {
      auto it = pages_.find((addr + i) / kPage);
      data[i] = (it != pages_.end()) ? it->second[(addr + i) % kPage] : garbage ? junk(addr + i) : 0;
    }
  }

private:
  static uint8_t junk(uint64_t a) {
    a = (a ^ (a >> 31)) * 0x9e3779b97f4a7c15ull;
    return uint8_t(a >> 56);
  }
  std::array<uint8_t, kPage>& page(uint64_t addr, bool garbage) {
    auto it = pages_.find(addr / kPage);
    if (it != pages_.end())
      return it->second;
    auto& p = pages_[addr / kPage];
    if (garbage)
      for (uint64_t i = 0; i < kPage; ++i)
        p[i] = junk(addr / kPage * kPage + i);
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
        mem_garbage_(env_or("FOLDSIM_EMUL_MEM_GARBAGE", 0) != 0),
        rng_(env_or("FOLDSIM_EMUL_SEED", 1) | 1) {
#if FOLDSIM_HBM_MASTERS > 0
    // (The same memory as the masters', in time: its latency in hbm_clk cycles.)
    hbm_garbage_ = env_or("FOLDSIM_EMUL_HBM_ZERO", 0) == 0;
#ifdef FOLDSIM_HBM_KCLK
    hbm_latency_ = env_or("FOLDSIM_EMUL_HBM_LATENCY", mem_latency_);
#else
    hbm_latency_ = env_or("FOLDSIM_EMUL_HBM_LATENCY", mem_latency_ * FOLDSIM_HBM_MHZ / FOLDSIM_KERNEL_MHZ);
    k_period_ = 1000000.0 / FOLDSIM_KERNEL_MHZ;
    h_period_ = 1000000.0 / FOLDSIM_HBM_MHZ;
    h_next_ = h_period_ * 0.37;
#endif
#endif
  }

  ~Impl() {
    // What the virtual memories' controllers asked of device memory.
    for (int k = FOLDSIM_MEM_MASTERS; k < FOLDSIM_AXI_PORTS; ++k) {
      const auto& p = ports_[k];
      fprintf(stderr, "[foldsim] vmem %d%s (master %d): %lu reads, %lu writes; %lu beats read, %lu written\n",
              k - FOLDSIM_MEM_MASTERS, FOLDSIM_VMEM_MASTERS < FOLDSIM_VMEM_COUNT ? " and its sharers" : "", k,
              (unsigned long)p.n_ar, (unsigned long)p.n_aw, (unsigned long)p.n_r, (unsigned long)p.n_w);
    }
#if FOLDSIM_HBM_MASTERS > 0
    for (int k = 0; k < FOLDSIM_HBM_MASTERS; ++k) {
      const auto& p = hports_[k];
      fprintf(stderr, "[foldsim] hbm master %d: %lu reads, %lu writes; %lu beats read, %lu written (%u bits)\n", k,
              (unsigned long)p.n_ar, (unsigned long)p.n_aw, (unsigned long)p.n_r, (unsigned long)p.n_w, kHBeat * 8);
    }
#endif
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
#if FOLDSIM_HBM_MASTERS > 0
    bind_hbm();
#ifndef FOLDSIM_HBM_KCLK
    top_->hbm_clk = 0;
#endif
#endif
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
    for (int i = 0; i < kRegCycles && !b; ++i) {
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
    for (int i = 0; i < kRegCycles && !r; ++i) {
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
    memory_.write(addr, static_cast<const uint8_t*>(data), size, nullptr, mem_garbage_);
    return 0;
  }

  int mem_read(uint64_t addr, void* data, uint64_t size) {
    std::lock_guard<std::mutex> lock(mutex_);
    memory_.read(addr, static_cast<uint8_t*>(data), size, mem_garbage_);
    return 0;
  }

private:
  using id_t = std::remove_reference_t<decltype(Vfoldsim_afu::m_axi_mem_0_rid)>;

  // Master k's memory: device memory, or (the host master) this process's.
  bool host_port(int k) const { return k >= FOLDSIM_AXI_PORTS; }
  void port_read(int k, uint64_t addr, uint8_t* data, uint64_t size) {
    if (host_port(k))
      std::memcpy(data, reinterpret_cast<const void*>(uintptr_t(addr)), size);
    else
      memory_.read(addr, data, size, mem_garbage_);
  }
  void port_write(int k, uint64_t addr, const uint8_t* data, uint64_t size, const uint8_t* strobe) {
    if (!host_port(k)) {
      memory_.write(addr, data, size, strobe, mem_garbage_);
      return;
    }
    auto* dst = reinterpret_cast<uint8_t*>(uintptr_t(addr));
    for (uint64_t i = 0; i < size; ++i)
      if (strobe == nullptr || strobe[i])
        dst[i] = data[i];
  }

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
#ifdef FOLDSIM_HOST_PORT
    {
      port_t& p = ports_[FOLDSIM_AXI_PORTS];
      p.awvalid = &top_->m_axi_host_awvalid; p.awready = &top_->m_axi_host_awready;
      p.wvalid = &top_->m_axi_host_wvalid;   p.wready = &top_->m_axi_host_wready;
      p.arvalid = &top_->m_axi_host_arvalid; p.arready = &top_->m_axi_host_arready;
      p.rvalid = &top_->m_axi_host_rvalid;   p.rready = &top_->m_axi_host_rready;
      p.rlast = &top_->m_axi_host_rlast;     p.rid = &top_->m_axi_host_rid;
      p.rresp = &top_->m_axi_host_rresp;     p.bvalid = &top_->m_axi_host_bvalid;
      p.bready = &top_->m_axi_host_bready;   p.bid = &top_->m_axi_host_bid;
      p.bresp = &top_->m_axi_host_bresp;     p.awaddr = &top_->m_axi_host_awaddr;
      p.araddr = &top_->m_axi_host_araddr;   p.wstrb = &top_->m_axi_host_wstrb;
      p.wdata = &top_->m_axi_host_wdata;     p.rdata = &top_->m_axi_host_rdata;
      p.awlen = &top_->m_axi_host_awlen;     p.arlen = &top_->m_axi_host_arlen;
      p.awid = &top_->m_axi_host_awid;       p.arid = &top_->m_axi_host_arid;
    }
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
    for (int k = 0; k < FOLDSIM_EMUL_PORTS; ++k) {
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
#if FOLDSIM_HBM_MASTERS > 0 && !defined(FOLDSIM_HBM_KCLK)
    // The hbm_clk edges up to this kernel edge (an edge at the same time first).
    while (h_next_ <= k_next_) {
      hbm_edge();
      h_next_ += h_period_;
    }
    k_next_ += k_period_;
#endif
    drive_memory();
#if FOLDSIM_HBM_MASTERS > 0 && defined(FOLDSIM_HBM_KCLK)
    hdrive();
#endif
    top_->eval();
#if FOLDSIM_HBM_MASTERS > 0 && defined(FOLDSIM_HBM_KCLK)
    hsample();
#endif
    std::array<sample_t, FOLDSIM_EMUL_PORTS> smp;
    for (int k = 0; k < FOLDSIM_EMUL_PORTS; ++k) {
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
#if FOLDSIM_HBM_MASTERS > 0 && defined(FOLDSIM_HBM_KCLK)
    ++h_cycle_;
    hprocess();
#endif

    // Each block of the target's memory belongs to one port, and each
    // virtual memory's region to its controller's, so the order the ports
    // are served in is not visible.
    for (int k = 0; k < FOLDSIM_EMUL_PORTS; ++k) {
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
          port_read(k, x.araddr + uint64_t(i) * kBeat, req.data.data(), kBeat);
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
          port_write(k, a.addr + uint64_t(a.done) * kBeat, p.w.front().data(), kBeat, p.w.front().data() + kBeat);
        p.w.pop_front();
        if (++a.done == a.beats) {
          p.writes.push_back({due(k, p.writes.empty() ? 0 : p.writes.back().at), a.id, std::move(p.pend)});
          p.pend.clear();
          p.aw.pop_front();
        }
      }
      if (x.b_fire) {
        for (const auto& bt : p.writes.front().beats)
          port_write(k, bt.first, bt.second.data(), kBeat, bt.second.data() + kBeat);
        p.writes.pop_front();
        p.b_up = false;
      }
    }
  }

#if FOLDSIM_HBM_MASTERS > 0
  // A direct HBM master (256 or 512 bits, one id): reads and writes in order, a read
  // taking memory's words as its AR is taken, a write reaching memory only at
  // its B, each answered hbm_latency_ hbm_clk cycles on (stressed as the
  // masters: FOLDSIM_EMUL_STALL, FOLDSIM_EMUL_MEM_JITTER). Bytes never written
  // read as garbage (FOLDSIM_EMUL_HBM_ZERO=1: zero).
  using hwide_t = std::remove_reference_t<decltype(Vfoldsim_afu::m_axi_hbm_0_wdata)>;
  using hstrb_t = std::remove_reference_t<decltype(Vfoldsim_afu::m_axi_hbm_0_wstrb)>;
  // (A beat's bytes: the port's width, 256 bits or, FOLDSIM_HBM_KCLK_512, 512.)
  static constexpr uint32_t kHBeat = sizeof(hwide_t);
  static_assert(kHBeat == 32 || kHBeat == 64, "direct HBM masters of 256 or 512 bits");
  struct hport_t {
    CData *awvalid, *awready, *wvalid, *wready, *wlast, *arvalid, *arready;
    CData *rvalid, *rready, *rlast, *rresp, *bvalid, *bready, *bresp;
    CData *awlen, *arlen;
    QData *awaddr, *araddr;
    hstrb_t* wstrb;
    hwide_t *wdata, *rdata;
    struct read_t {
      uint64_t at;
      std::array<uint8_t, kHBeat> data;
      bool last;
    };
    struct burst_t {
      uint64_t addr;
      uint32_t beats, done;
    };
    struct write_t {
      uint64_t at;
      std::vector<std::pair<uint64_t, std::array<uint8_t, 2 * kHBeat>>> beats;
    };
    std::deque<read_t> reads;
    std::deque<burst_t> aw;
    std::deque<std::array<uint8_t, 2 * kHBeat>> w;
    std::deque<write_t> writes;
    std::vector<std::pair<uint64_t, std::array<uint8_t, 2 * kHBeat>>> pend;
    uint64_t n_ar = 0, n_aw = 0, n_r = 0, n_w = 0;
    bool r_up = false, b_up = false;
  };

#define FOLDSIM_HPORT(i)                                                                     \
  {                                                                                          \
    hport_t& p = hports_[i];                                                                 \
    p.awvalid = &top_->m_axi_hbm_##i##_awvalid; p.awready = &top_->m_axi_hbm_##i##_awready;  \
    p.wvalid = &top_->m_axi_hbm_##i##_wvalid;   p.wready = &top_->m_axi_hbm_##i##_wready;    \
    p.wlast = &top_->m_axi_hbm_##i##_wlast;                                                  \
    p.arvalid = &top_->m_axi_hbm_##i##_arvalid; p.arready = &top_->m_axi_hbm_##i##_arready;  \
    p.rvalid = &top_->m_axi_hbm_##i##_rvalid;   p.rready = &top_->m_axi_hbm_##i##_rready;    \
    p.rlast = &top_->m_axi_hbm_##i##_rlast;     p.rresp = &top_->m_axi_hbm_##i##_rresp;      \
    p.bvalid = &top_->m_axi_hbm_##i##_bvalid;   p.bready = &top_->m_axi_hbm_##i##_bready;    \
    p.bresp = &top_->m_axi_hbm_##i##_bresp;     p.awaddr = &top_->m_axi_hbm_##i##_awaddr;    \
    p.araddr = &top_->m_axi_hbm_##i##_araddr;   p.wstrb = &top_->m_axi_hbm_##i##_wstrb;      \
    p.wdata = &top_->m_axi_hbm_##i##_wdata;     p.rdata = &top_->m_axi_hbm_##i##_rdata;      \
    p.awlen = &top_->m_axi_hbm_##i##_awlen;     p.arlen = &top_->m_axi_hbm_##i##_arlen;      \
  }
  void bind_hbm() {
#if FOLDSIM_HBM_MASTERS > 0
    FOLDSIM_HPORT(0)
#endif
#if FOLDSIM_HBM_MASTERS > 1
    FOLDSIM_HPORT(1)
#endif
#if FOLDSIM_HBM_MASTERS > 2
    FOLDSIM_HPORT(2)
#endif
#if FOLDSIM_HBM_MASTERS > 3
    FOLDSIM_HPORT(3)
#endif
#if FOLDSIM_HBM_MASTERS > 4
    FOLDSIM_HPORT(4)
#endif
#if FOLDSIM_HBM_MASTERS > 5
    FOLDSIM_HPORT(5)
#endif
#if FOLDSIM_HBM_MASTERS > 6
    FOLDSIM_HPORT(6)
#endif
#if FOLDSIM_HBM_MASTERS > 7
    FOLDSIM_HPORT(7)
#endif
#if FOLDSIM_HBM_MASTERS > 8
    FOLDSIM_HPORT(8)
#endif
#if FOLDSIM_HBM_MASTERS > 9
    FOLDSIM_HPORT(9)
#endif
#if FOLDSIM_HBM_MASTERS > 10
    FOLDSIM_HPORT(10)
#endif
#if FOLDSIM_HBM_MASTERS > 11
    FOLDSIM_HPORT(11)
#endif
#if FOLDSIM_HBM_MASTERS > 12
    FOLDSIM_HPORT(12)
#endif
#if FOLDSIM_HBM_MASTERS > 13
    FOLDSIM_HPORT(13)
#endif
#if FOLDSIM_HBM_MASTERS > 14
    FOLDSIM_HPORT(14)
#endif
#if FOLDSIM_HBM_MASTERS > 15
    FOLDSIM_HPORT(15)
#endif
#if FOLDSIM_HBM_MASTERS > 16
    FOLDSIM_HPORT(16)
#endif
#if FOLDSIM_HBM_MASTERS > 17
    FOLDSIM_HPORT(17)
#endif
#if FOLDSIM_HBM_MASTERS > 18
    FOLDSIM_HPORT(18)
#endif
#if FOLDSIM_HBM_MASTERS > 19
    FOLDSIM_HPORT(19)
#endif
#if FOLDSIM_HBM_MASTERS > 20
    FOLDSIM_HPORT(20)
#endif
#if FOLDSIM_HBM_MASTERS > 21
    FOLDSIM_HPORT(21)
#endif
#if FOLDSIM_HBM_MASTERS > 22
    FOLDSIM_HPORT(22)
#endif
#if FOLDSIM_HBM_MASTERS > 23
    FOLDSIM_HPORT(23)
#endif
#if FOLDSIM_HBM_MASTERS > 24
    FOLDSIM_HPORT(24)
#endif
#if FOLDSIM_HBM_MASTERS > 25
    FOLDSIM_HPORT(25)
#endif
#if FOLDSIM_HBM_MASTERS > 26
    FOLDSIM_HPORT(26)
#endif
#if FOLDSIM_HBM_MASTERS > 27
    FOLDSIM_HPORT(27)
#endif
#if FOLDSIM_HBM_MASTERS > 28
    FOLDSIM_HPORT(28)
#endif
#if FOLDSIM_HBM_MASTERS > 29
    FOLDSIM_HPORT(29)
#endif
#if FOLDSIM_HBM_MASTERS > 30
    FOLDSIM_HPORT(30)
#endif
#if FOLDSIM_HBM_MASTERS > 31
    FOLDSIM_HPORT(31)
#endif
#if FOLDSIM_HBM_MASTERS > 32
    FOLDSIM_HPORT(32)
#endif
#if FOLDSIM_HBM_MASTERS > 33
    FOLDSIM_HPORT(33)
#endif
#if FOLDSIM_HBM_MASTERS > 34
    FOLDSIM_HPORT(34)
#endif
#if FOLDSIM_HBM_MASTERS > 35
    FOLDSIM_HPORT(35)
#endif
#if FOLDSIM_HBM_MASTERS > 36
    FOLDSIM_HPORT(36)
#endif
#if FOLDSIM_HBM_MASTERS > 37
    FOLDSIM_HPORT(37)
#endif
#if FOLDSIM_HBM_MASTERS > 38
    FOLDSIM_HPORT(38)
#endif
#if FOLDSIM_HBM_MASTERS > 39
    FOLDSIM_HPORT(39)
#endif
#if FOLDSIM_HBM_MASTERS > 40
    FOLDSIM_HPORT(40)
#endif
#if FOLDSIM_HBM_MASTERS > 41
    FOLDSIM_HPORT(41)
#endif
#if FOLDSIM_HBM_MASTERS > 42
    FOLDSIM_HPORT(42)
#endif
#if FOLDSIM_HBM_MASTERS > 43
    FOLDSIM_HPORT(43)
#endif
#if FOLDSIM_HBM_MASTERS > 44
    FOLDSIM_HPORT(44)
#endif
#if FOLDSIM_HBM_MASTERS > 45
    FOLDSIM_HPORT(45)
#endif
#if FOLDSIM_HBM_MASTERS > 46
    FOLDSIM_HPORT(46)
#endif
#if FOLDSIM_HBM_MASTERS > 47
    FOLDSIM_HPORT(47)
#endif
#if FOLDSIM_HBM_MASTERS > 48
    FOLDSIM_HPORT(48)
#endif
#if FOLDSIM_HBM_MASTERS > 49
    FOLDSIM_HPORT(49)
#endif
#if FOLDSIM_HBM_MASTERS > 50
    FOLDSIM_HPORT(50)
#endif
#if FOLDSIM_HBM_MASTERS > 51
    FOLDSIM_HPORT(51)
#endif
#if FOLDSIM_HBM_MASTERS > 52
    FOLDSIM_HPORT(52)
#endif
#if FOLDSIM_HBM_MASTERS > 53
    FOLDSIM_HPORT(53)
#endif
#if FOLDSIM_HBM_MASTERS > 54
    FOLDSIM_HPORT(54)
#endif
#if FOLDSIM_HBM_MASTERS > 55
    FOLDSIM_HPORT(55)
#endif
#if FOLDSIM_HBM_MASTERS > 56
    FOLDSIM_HPORT(56)
#endif
#if FOLDSIM_HBM_MASTERS > 57
    FOLDSIM_HPORT(57)
#endif
#if FOLDSIM_HBM_MASTERS > 58
    FOLDSIM_HPORT(58)
#endif
#if FOLDSIM_HBM_MASTERS > 59
    FOLDSIM_HPORT(59)
#endif
#if FOLDSIM_HBM_MASTERS > 60
    FOLDSIM_HPORT(60)
#endif
#if FOLDSIM_HBM_MASTERS > 61
    FOLDSIM_HPORT(61)
#endif
#if FOLDSIM_HBM_MASTERS > 62
    FOLDSIM_HPORT(62)
#endif
#if FOLDSIM_HBM_MASTERS > 63
    FOLDSIM_HPORT(63)
#endif
  }
#undef FOLDSIM_HPORT

  bool hcoin() {
    if (stall_ == 0)
      return true;
    rng_ ^= rng_ << 13; rng_ ^= rng_ >> 7; rng_ ^= rng_ << 17;
    return (rng_ % 100) >= stall_;
  }
  uint64_t hdue(uint64_t last) {
    uint64_t at = h_cycle_ + hbm_latency_;
    if (jitter_ != 0) {
      rng_ ^= rng_ << 13; rng_ ^= rng_ >> 7; rng_ ^= rng_ << 17;
      at += rng_ % (jitter_ + 1);
    }
    return at < last ? last : at;
  }

  // The masters' inputs before an edge of their clock.
  void hdrive() {
    for (auto& p : hports_) {
      *p.awready = hcoin();
      *p.wready = hcoin();
      *p.arready = hcoin();
      const bool r = p.r_up || (!p.reads.empty() && p.reads.front().at <= h_cycle_ && hcoin());
      p.r_up = r;
      *p.rvalid = r;
      if (r)
        std::memcpy(p.rdata->data(), p.reads.front().data.data(), kHBeat);
      *p.rlast = r ? p.reads.front().last : 1;
      *p.rresp = 0;
      const bool b = p.b_up || (!p.writes.empty() && p.writes.front().at <= h_cycle_ && hcoin());
      p.b_up = b;
      *p.bvalid = b;
      *p.bresp = 0;
    }
  }

  // The handshakes as the kernel offered them before the edge.
  struct hsample_t {
    bool ar, aw, w, r_fire, b_fire;
    uint64_t araddr, awaddr;
    uint32_t arlen, awlen;
    std::array<uint8_t, 2 * kHBeat> wbeat;
  };
  void hsample() {
    for (int k = 0; k < FOLDSIM_HBM_MASTERS; ++k) {
      auto& p = hports_[k];
      auto& x = hsmp_[k];
      x.ar = *p.arvalid && *p.arready;
      x.araddr = *p.araddr;
      x.arlen = *p.arlen;
      x.aw = *p.awvalid && *p.awready;
      x.awaddr = *p.awaddr;
      x.awlen = *p.awlen;
      x.w = *p.wvalid && *p.wready;
      if (x.w) {
        std::memcpy(x.wbeat.data(), p.wdata->data(), kHBeat);
        for (uint32_t i = 0; i < kHBeat; ++i)
          x.wbeat[kHBeat + i] = (uint64_t(*p.wstrb) >> i) & 1;
      }
      x.r_fire = *p.rvalid && *p.rready;
      x.b_fire = *p.bvalid && *p.bready;
    }
  }

  // After the edge: what memory does with them.
  void hprocess() {
    for (int k = 0; k < FOLDSIM_HBM_MASTERS; ++k) {
      auto& p = hports_[k];
      const auto& x = hsmp_[k];
      if (axi_trace_ != nullptr) {
        if (x.ar)
          fprintf(axi_trace_, "h%lu h%d:AR %lx\n", (unsigned long)h_cycle_, k, (unsigned long)x.araddr);
        if (x.aw)
          fprintf(axi_trace_, "h%lu h%d:AW %lx\n", (unsigned long)h_cycle_, k, (unsigned long)x.awaddr);
      }
      if (x.ar) {
        ++p.n_ar;
        for (uint32_t i = 0; i <= x.arlen; ++i) {
          hport_t::read_t rd;
          rd.at = hdue(p.reads.empty() ? 0 : p.reads.back().at);
          memory_.read(x.araddr + uint64_t(i) * kHBeat, rd.data.data(), kHBeat, hbm_garbage_);
          rd.last = (i == x.arlen);
          p.reads.push_back(rd);
        }
      }
      if (x.r_fire) {
        ++p.n_r;
        p.reads.pop_front();
        p.r_up = false;
      }
      if (x.aw) {
        ++p.n_aw;
        p.aw.push_back({x.awaddr, x.awlen + 1u, 0});
      }
      if (x.w) {
        ++p.n_w;
        p.w.push_back(x.wbeat);
      }
      while (!p.aw.empty() && !p.w.empty()) {
        auto& a = p.aw.front();
        p.pend.emplace_back(a.addr + uint64_t(a.done) * kHBeat, p.w.front());
        p.w.pop_front();
        if (++a.done == a.beats) {
          p.writes.push_back({hdue(p.writes.empty() ? 0 : p.writes.back().at), std::move(p.pend)});
          p.pend.clear();
          p.aw.pop_front();
        }
      }
      if (x.b_fire) {
        for (const auto& bt : p.writes.front().beats)
          memory_.write(bt.first, bt.second.data(), kHBeat, bt.second.data() + kHBeat, hbm_garbage_);
        p.writes.pop_front();
        p.b_up = false;
      }
    }
  }

#ifndef FOLDSIM_HBM_KCLK
  // One rising edge of hbm_clk (ap_clk low).
  void hbm_edge() {
    top_->hbm_clk = 0;
    top_->eval();
    hdrive();
    top_->eval();
    hsample();
    top_->hbm_clk = 1;
    top_->eval();
    ++h_cycle_;
    hprocess();
  }
#endif

  std::array<hsample_t, FOLDSIM_HBM_MASTERS> hsmp_;
  std::array<hport_t, FOLDSIM_HBM_MASTERS> hports_;
  uint64_t hbm_latency_ = 0, h_cycle_ = 0;
  bool hbm_garbage_ = true;
  double k_period_ = 0, h_period_ = 0, h_next_ = 0, k_next_ = 0;
#endif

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
  uint64_t stall_, stall_from_, jitter_, id_serial_, max_reads_;
  bool mem_garbage_;
  uint64_t rng_;
  FILE* trace_ = nullptr;
  FILE* axi_trace_ = nullptr;
  FILE* reg_trace_ = nullptr;
  std::array<port_t, FOLDSIM_EMUL_PORTS> ports_;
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
