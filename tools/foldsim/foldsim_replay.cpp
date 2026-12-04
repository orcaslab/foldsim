// foldsim_replay.cpp: the unfolded design in Verilator, driven a target cycle at a time, with its state read
// and written by name through VPI (C10: snapshot and replay). Design-independent: the top's class and header
// come from -DVTOP=<class> -DVTOP_H="<header>"; ports and state are found by name (build with --vpi
// --public-flat-rw).
//
//   +clock=<port>  +stim=<hex file: a line a cycle, the inputs concatenated; `<hex>*<n>`: n cycles of it>
//   +ins=<name:width,...>  +outs=<name:width,...>  +from=<F> +cycles=<K>: runs target cycles F..F+K-1
//   (stimulus lines F..)
//   +preroll=<N>: first runs stimulus cycles 0..N-1 (the design's reset), then jumps to F
//   +load=<state file>: written into the design before cycle F (after the preroll)
//   +dump=<state file> +dump_at=<T>: every register and memory as it is before cycle T's edge (several: comma
//   separated lists of files and cycles, in the same order)
//   +list=<file>: every register and memory by name with its bits and range, then exit
//   +classify=<file> +classified=<file>: which names are state the model has not (see below), then exit
//   +trace=<file>: the outputs of each cycle run (as foldsim_gate.py's traces)  +vcd=<file>
//   [+trace_from=<T>: the trace from cycle T on only (a run from cycle 0 to a late window, traced in the window)]
//   [+vcd_from=<T>: the waveform from cycle T on only (a preroll of many cycles without one)]
//   +probe=<file> +probe_out=<file>: trace records read from the design each cycle (C6's reference; see below)
// State file lines: `R <name> <hex>` (a register) and `M <name> <index> <hex>` (a memory word).
// A loaded file also has `B <name> <index or -1> <lsb> <bits> <hex>` (a run of bits of a register or memory
// word; its other bits stay) and, for a folded pipeline's results on their way at the snapshot,
// `Q <id> <depth> always | terms <n> {<name> <index> <bit>}... | probe <name> <index> <bit>` (how its enabled
// edges are told) and `F <id> <j> <n> {gate: <name> <index> <bit>}... <name> <index> <lsb> <bits> <hex>` (the
// bits its last layer has after its j-th enabled edge from the load, where the gates are on).
#include <sys/wait.h>
#include <unistd.h>
#include <sstream>
#include VTOP_H
#include "verilated.h"
#include "verilated_vpi.h"
#include "verilated_vcd_c.h"
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <functional>
#include <iostream>
#include <map>
#include <set>
#include <string>
#include <vector>

static std::vector<std::string> theArgs;
// +<name>=<value> of the command line (the whole name).
static std::string arg(const char *name, const char *dflt = "") {
  std::string key = std::string("+") + name + "=";
  for (auto &a : theArgs)
    if (a.compare(0, key.size(), key) == 0) return a.substr(key.size());
  return dflt;
}
// The stimulus: a line a target cycle, or `<line>*<n>` for n cycles of one line (a run of 10^9 cycles of a kernel
// whose inputs are mostly idle). stim[t] is cycle t's line; segment(t) says which run it is in.
struct Stim {
  std::vector<long> start;         // the first cycle of each run
  std::vector<std::string> line;   // its line
  long cycles = 0;
  mutable size_t at = 0;           // the run last asked for (the cycles are asked for in order)
  explicit Stim(const std::string &path) {
    std::ifstream f(path);
    std::string l;
    while (std::getline(f, l)) {
      size_t star = l.find('*');
      long n = star == std::string::npos ? 1 : atol(l.c_str() + star + 1);
      if (star != std::string::npos) l.resize(star);
      if (n <= 0) continue;
      start.push_back(cycles);
      line.push_back(l);
      cycles += n;
    }
  }
  long size() const { return cycles; }
  size_t segment(long t) const {
    if (at < start.size() && start[at] <= t && (at + 1 == start.size() || t < start[at + 1])) return at;
    if (at + 1 < start.size() && start[at + 1] <= t && (at + 2 == start.size() || t < start[at + 2])) return ++at;
    at = size_t(std::upper_bound(start.begin(), start.end(), t) - start.begin()) - 1;
    return at;
  }
  const std::string &operator[](long t) const { return line[segment(t)]; }
};
// A port of the top is the Verilated model's own member (VPI reaches only the module scope's copy of it, which
// the model drives): REPLAY_PORTS(X) lists them, X(name, bits), from foldsim_snapshot.py.
struct PortRef {
  unsigned width = 0;
  std::function<void(const std::string &)> set;
  std::function<std::string()> get;
};
static unsigned hexDigit(char c) { return c <= '9' ? c - '0' : (c | 32) - 'a' + 10; }
template <class T> static void setBits(T &port, unsigned width, const std::string &hex) {
  uint64_t v = 0;
  for (char c : hex) v = (v << 4) | hexDigit(c);
  port = T(v);
}
template <size_t N> static void setBits(VlWide<N> &port, unsigned width, const std::string &hex) {
  for (size_t w = 0; w < N; w++) port[w] = 0;
  for (size_t i = 0; i < hex.size(); i++) {
    unsigned bit = unsigned(hex.size() - 1 - i) * 4;
    if (bit / 32 < N) port[bit / 32] |= uint32_t(hexDigit(hex[i])) << (bit % 32);
  }
}
template <class T> static std::string getBits(const T &port, unsigned width) {
  std::string out;
  for (int d = int((width + 3) / 4) - 1; d >= 0; d--) out += "0123456789abcdef"[(uint64_t(port) >> (d * 4)) & 15];
  return out;
}
template <size_t N> static std::string getBits(const VlWide<N> &port, unsigned width) {
  std::string out;
  for (int d = int((width + 3) / 4) - 1; d >= 0; d--) out += "0123456789abcdef"[(port[d * 4 / 32] >> (d * 4 % 32)) & 15];
  return out;
}
static std::map<std::string, PortRef> thePorts;
static void bindPorts(VTOP *top) {
#define X(name, bits)                                                                                        \
  thePorts[#name] = PortRef{bits, [top](const std::string &h) { setBits(top->name, bits, h); },              \
                            [top]() { return getBits(top->name, bits); }};
  REPLAY_PORTS(X)
#undef X
}
static PortRef *portHandle(const std::string &, const std::string &name) {
  auto it = thePorts.find(name);
  return it == thePorts.end() ? nullptr : &it->second;
}
struct Port { std::string name; unsigned width; PortRef *h; };
static std::vector<Port> ports(const std::string &spec, const std::string &top) {
  std::vector<Port> out;
  size_t at = 0;
  while (at < spec.size()) {
    size_t c = spec.find(',', at);
    if (c == std::string::npos) c = spec.size();
    std::string item = spec.substr(at, c - at);
    size_t colon = item.rfind(':');
    Port p{item.substr(0, colon), unsigned(atoi(item.c_str() + colon + 1)), nullptr};
    p.h = portHandle(top, p.name);
    if (!p.h) { fprintf(stderr, "replay: no port %s\n", p.name.c_str()); exit(2); }
    out.push_back(p);
    at = c + 1;
  }
  return out;
}
static void put(PortRef *p, const std::string &hex) { p->set(hex); }
static std::string get(PortRef *p) { return p->get(); }
static void put(vpiHandle h, const std::string &hex) {
  s_vpi_value v; v.format = vpiHexStrVal; v.value.str = (PLI_BYTE8 *)hex.c_str();
  vpi_put_value(h, &v, nullptr, vpiNoDelay);
}
static std::string get(vpiHandle h) {
  s_vpi_value v; v.format = vpiHexStrVal; vpi_get_value(h, &v);
  return v.value.str;
}
static std::string theTop;
// Every variable below a scope: f(name relative to the top, handle, is a memory).
static void walk(vpiHandle scope, const std::string &prefix,
                 const std::function<void(const std::string &, vpiHandle, bool)> &f) {
  // (Verilator lists a scope under more than one relation: each name once.)
  static std::set<std::string> seen;
  if (prefix.empty()) seen.clear();
  for (int kind : {vpiReg, vpiMemory}) {
    vpiHandle it = vpi_iterate(kind, scope);
    while (vpiHandle h = it ? vpi_scan(it) : nullptr) {
      int type = vpi_get(vpiType, h);
      // (Its own full name: Verilator lists a scope whose name starts with "__" under its parent's parent.)
      std::string name = vpi_get_str(vpiFullName, h);
      if (name.compare(0, theTop.size() + 1, theTop + ".") == 0) name = name.substr(theTop.size() + 1);
      else name = prefix + vpi_get_str(vpiName, h);
      if (!seen.insert(name).second) continue;
      f(name, h, type == vpiMemory || type == vpiRegArray || type == vpiNetArray);
    }
  }
  for (int kind : {vpiModule, vpiInternalScope}) {
    vpiHandle it = vpi_iterate(kind, scope);
    while (vpiHandle h = it ? vpi_scan(it) : nullptr)
      if (seen.insert(prefix + vpi_get_str(vpiName, h) + ".").second)
        walk(h, prefix + vpi_get_str(vpiName, h) + ".", f);
  }
}
static int range(vpiHandle h, int which) {
  vpiHandle r = vpi_handle(which, h);
  s_vpi_value v; v.format = vpiIntVal; vpi_get_value(r, &v);
  return v.value.integer;
}
static void dumpAll(vpiHandle topScope, const std::string &file) {
  FILE *f = fopen(file.c_str(), "w");
  walk(topScope, "", [&](const std::string &n, vpiHandle h, bool mem) {
    if (!mem) { fprintf(f, "R %s %s\n", n.c_str(), get(h).c_str()); return; }
    int l = range(h, vpiLeftRange), r = range(h, vpiRightRange);
    for (int i = std::min(l, r); i <= std::max(l, r); i++)
      fprintf(f, "M %s %d %s\n", n.c_str(), i, get(vpi_handle_by_index(h, i)).c_str());
  });
  fclose(f);
}
// A run of bits of a register, or of one element of a memory (index >= 0).
struct Bits { vpiHandle h = nullptr; unsigned lsb = 0, bits = 0; };
static unsigned digit(char c) { return c <= '9' ? c - '0' : (c | 32) - 'a' + 10; }
static std::string getRun(const Bits &b) {
  std::string all = get(b.h), out;
  auto bit = [&](unsigned i) { size_t d = i / 4; return d < all.size() ? (digit(all[all.size() - 1 - d]) >> (i % 4)) & 1 : 0u; };
  for (int d = int((b.bits + 3) / 4) - 1; d >= 0; d--) {
    unsigned v = 0;
    for (unsigned k = 0; k < 4; k++) if (d * 4 + k < b.bits) v |= bit(b.lsb + d * 4 + k) << k;
    out += "0123456789abcdef"[v];
  }
  return out;
}
static void putRun(const Bits &b, const std::string &hex) {
  std::string all = get(b.h);
  for (unsigned i = 0; i < b.bits; i++) {
    size_t d = (b.lsb + i) / 4, s = i / 4;
    if (d >= all.size()) break;
    unsigned v = s < hex.size() ? (digit(hex[hex.size() - 1 - s]) >> (i % 4)) & 1 : 0;
    char &c = all[all.size() - 1 - d];
    unsigned x = digit(c);
    x = (x & ~(1u << ((b.lsb + i) % 4))) | (v << ((b.lsb + i) % 4));
    c = "0123456789abcdef"[x];
  }
  put(b.h, all);
}
// Bits as 64-bit words (low first) and back, from the hex strings ports and VPI give.
typedef std::vector<uint64_t> Word;
static Word fromHex(const std::string &hex, unsigned bits) {
  Word w((bits + 63) / 64 + 1, 0);
  for (size_t i = 0; i < hex.size(); i++) {
    unsigned at = unsigned(hex.size() - 1 - i) * 4;
    if (at / 64 < w.size()) w[at / 64] |= uint64_t(digit(hex[i])) << (at % 64);
  }
  w.resize((bits + 63) / 64);
  if (bits % 64 && !w.empty()) w.back() &= (uint64_t(1) << (bits % 64)) - 1;
  return w;
}
static std::string toHex(const Word &w, unsigned bits) {
  std::string out;
  for (int d = int((bits + 3) / 4) - 1; d >= 0; d--) out += "0123456789abcdef"[(w[d * 4 / 64] >> (d * 4 % 64)) & 15];
  return out.empty() ? "0" : out;
}
// The device memory of a virtual memory port vm<k>_ (as Simulation/Inputs/tb_pages.sv's vmem_bytes_model, the
// benches' model): each instance's rows, zero at the start; a read answered +vmlo to +vmhi host cycles after it is
// issued with the row as of its issue (a write of the same host cycle lands after it: read-first), writes by
// their mask (a mask bit enables data_bits / mask_bits bits), `free` 64 but on +vmfull percent of the host cycles.
// Its rows are in the simulator's dump as `M __vm<k> <instance << row_bits | row> <hex>` (rows never written
// left out: zero), and in +list as the memory __vm<k>.
struct DeviceMemory {
  std::string name;
  unsigned iw = 0, aw = 0, dw = 0, mw = 0;
  bool readFirst = false;  // a read and a write of one host cycle: the read sees the row before the write
  unsigned tw = 0;         // tag bits (a vmem-rings image): the row's instance the low iw - tw bits
  PortRef *rspValid, *rspInst, *rspData, *free, *rdValid, *rdInst, *rdRow, *wrValid, *wrInst, *wrRow, *wrData, *wrMask;
  std::map<uint64_t, Word> rows;
  std::map<uint64_t, std::pair<long, Word>> pending;  // instance -> (due host cycle, data)
  bool answering = false;
  uint64_t answered = 0;
};
static std::vector<DeviceMemory> deviceMemories() {
  std::vector<DeviceMemory> out;
  for (unsigned k = 0;; k++) {
    std::string p = "vm" + std::to_string(k) + "_";
    auto at = [&](const char *n) { auto it = thePorts.find(p + n); return it == thePorts.end() ? nullptr : &it->second; };
    if (!at("rd_valid")) break;
    DeviceMemory m;
    m.name = "__vm" + std::to_string(k);
    m.rspValid = at("rsp_valid"); m.rspInst = at("rsp_inst"); m.rspData = at("rsp_data"); m.free = at("free");
    m.rdValid = at("rd_valid"); m.rdInst = at("rd_inst"); m.rdRow = at("rd_row");
    m.wrValid = at("wr_valid"); m.wrInst = at("wr_inst"); m.wrRow = at("wr_row"); m.wrData = at("wr_data"); m.wrMask = at("wr_mask");
    if (!m.rspValid || !m.rspInst || !m.rspData || !m.rdInst || !m.rdRow || !m.wrValid || !m.wrInst || !m.wrRow ||
        !m.wrData || !m.wrMask) { fprintf(stderr, "replay: vm%u: not a virtual memory port\n", k); exit(2); }
    m.iw = m.rdInst->width; m.aw = m.rdRow->width; m.dw = m.wrData->width; m.mw = m.wrMask->width;
    out.push_back(m);
  }
  return out;
}
static uint64_t num(const std::string &hex) { uint64_t v = 0; for (char c : hex) v = (v << 4) | digit(c); return v; }
// The simulator's own run (+sim=1): its token channels driven as foldsim_gate.py's gate_sim does, input
// tokens offered for target cycles below +pause=<F> only until every output of cycles below F has left and
// the simulator has been idle +settle=<n> host cycles; there every register and memory of the simulator is
// written to +dump=<file> (its state after F target cycles) and, with +snap=<file>, the simulator's own
// readout engine is run (its 64-bit words, a line each); then the run goes on to +cycles=<T>.
// +set=<input>=<hex>,...: inputs held the whole run (foldsim_snapshot.py --set).
// Device memory (the simulator's vm<k>_ ports): a model of rows {instance, row} as the benches' (tb_vmem_multi:
// a host cycle's read and write of a row in its read-during-write order, a write by its byte enables), each
// read answered +vmlo=<n> to +vmhi=<n> host cycles later, `free` zero on +vmfull=<percent> of the host cycles;
// +vmmode=<read first>:<tag bits>,... a port each (foldsim_sim.json's vmem: a vmem-rings image's instance is
// its low bits below the tag). With device memory a pause is held only when also idle more than twice the
// longest stretch without a token seen before and no read is in flight. The dump has each port's written rows
// as `M __vm<k> <instance << row bits | row> <hex>` (+list: `M __vm<k> <bits> 0 <last>`).
// +restore=<words> +from=<F> +prime=<hold input>: a fresh simulator, held after its reset, is written with the
// words by its restore engine, runs one target cycle with the hold input at 1 (its outputs discarded) and then
// target cycles F.. (+trace: cycles F..T-1). +dump_end=<file>: every register and memory after the run, idle.
// +hold_at=<F> (a simulator built with --hold-at, C10): instead of withholding tokens, every input token is offered
// as it comes and the simulator holds itself (hold_at_enable, hold_at_cycle = F; `advance` is ANDed with the inverse
// of its prof_hold, as the kernel does); once it says it is held (hold_at_held), every output of the cycles below F
// has left and it has been idle +settle host cycles, the frames it started (hold_at_frames) must be F (else
// HOLD-MISMATCH, exit 1), the dump and readout are taken as above (the tokens still offered, the bubbles still
// random) and the hold is let go. A simulator whose readout is on its profile stream (a build with --profile: no
// snap_valid) gives the stream's words (prof_valid / prof_bits, prof_ready high) to +snap, a line each, for
// foldsim_profile.py's kind-6 decode.
// +spec=<D>;<select>=<valid>:<member>:...;... (a simulator built with spec groups, --axi-spec / --spec-groups:
// <out>/snapshot_spec.json): the environment of each group is closed-loop and speculates, as the kernel's memory
// endpoints do: a member's token for target cycle t holds 2^D values, value c the member's if the fires (valid &
// select) of t-1 (c's bit 0) .. t-D were c's bits, offered once the select's tokens up to t-D-1 have been taken
// (the fires before t-D known). The environment is a beat stream: the member's value with n fires before t is
// chunk n mod 2^D of the stimulus's field at t (its token's width, 2^D values wide), so a value of another fire
// count is another value. +resolved=<file>: the stimulus the design sees in the same run (a line a cycle, each input
// its design width: a member the chunk its true fire count picks), for the design's harness.
// +late=<percent>:<max>: an input token, once it may be offered, is held back 1..max more host cycles on percent
// of the tokens (an answer late). An input channel with a `<name>_soon` (--announced-env) is announced: soon is set
// a host cycle before the channel offers its next token, on all but +soonless=<percent> of those host cycles (a
// valid not announced is allowed), and never when it would not be.
static int simulator(VTOP *top, const std::string &topName, vpiHandle topScope) {
  auto h = [&](const std::string &n, bool need = true) {
    PortRef *x = portHandle(topName, n);
    if (!x && need) { fprintf(stderr, "replay: no port %s\n", n.c_str()); exit(2); }
    return x;
  };
  struct Chan {
    std::string name; unsigned width; PortRef *valid, *ready, *bits; long n = 0; bool v = false, r = false;
    PortRef *soon = nullptr;      // --announced-env
    bool promised = false;        // soon was set the host cycle before: this host cycle offers the next token
    int group = -1;               // a spec group's member
    std::map<long, long> from;    // +late: token -> the first host cycle it may be offered
  };
  auto chans = [&](const std::string &spec) {
    std::vector<Chan> out;
    size_t at = 0;
    while (at < spec.size()) {
      size_t c = spec.find(',', at);
      if (c == std::string::npos) c = spec.size();
      std::string item = spec.substr(at, c - at);
      size_t colon = item.rfind(':');
      Chan ch; ch.name = item.substr(0, colon); ch.width = unsigned(atoi(item.c_str() + colon + 1));
      ch.valid = h(ch.name + "_valid"); ch.ready = h(ch.name + "_ready"); ch.bits = h(ch.name + "_bits");
      out.push_back(ch);
      at = c + 1;
    }
    return out;
  };
  auto ins = chans(arg("ins")), outs = chans(arg("outs"));
  for (auto &c : ins) c.soon = h(c.name + "_soon", false);
  // Spec groups (+spec): each group's select output, valid input, members, and what is known of its fires.
  struct Group {
    size_t select = 0, valid = 0;
    std::vector<char> sel;        // the select's tokens taken, in order (target cycles 0..)
    std::vector<long> before{0};  // fires before cycle s, for s up to sel.size()
  };
  std::vector<Group> groups;
  unsigned depth = 0;
  {
    std::string spec = arg("spec");
    std::stringstream ss(spec);
    std::string item;
    bool first = true;
    auto chanOf = [&](std::vector<Chan> &cs, const std::string &n) {
      for (size_t i = 0; i < cs.size(); i++) if (cs[i].name == n) return i;
      fprintf(stderr, "replay: +spec: no channel %s\n", n.c_str());
      exit(2);
    };
    while (std::getline(ss, item, ';')) {
      if (first) { depth = unsigned(atoi(item.c_str())); first = false; continue; }
      size_t eq = item.find('=');
      Group g;
      g.select = chanOf(outs, item.substr(0, eq));
      std::stringstream ms(item.substr(eq + 1));
      std::string m;
      bool head = true;
      while (std::getline(ms, m, ':')) {
        size_t i = chanOf(ins, m);
        if (head) g.valid = i;
        head = false;
        ins[i].group = int(groups.size());
        if (ins[i].width % (1u << depth)) { fprintf(stderr, "replay: +spec: %s is not 2^%u values wide\n", m.c_str(), depth); exit(2); }
      }
      groups.push_back(g);
    }
    if (!groups.empty() && (depth < 1 || depth > 2)) { fprintf(stderr, "replay: +spec: depth %u\n", depth); return 2; }
  }
  int late = 0, lateMax = 1, soonless = atoi(arg("soonless", "0").c_str());
  {
    std::string l = arg("late", "0:1");
    late = atoi(l.c_str());
    lateMax = std::max(1, atoi(l.substr(l.find(':') + 1).c_str()));
  }
  // The design's hold input (foldsim-restore-prime), a channel of its own: 0 in every target cycle but the
  // restore's prime cycle.
  std::vector<Chan> primes = chans(arg("prime").empty() ? "" : arg("prime") + ":1");
  PortRef *clk = h("hostClock"), *rst = h("hostReset"), *adv = h("advance", false);
  // +set=<input>=<hex>,...: inputs held at a value the whole run (foldsim_snapshot.py --set).
  {
    std::string spec = arg("set");
    for (size_t at = 0; at < spec.size();) {
      size_t c = spec.find(',', at);
      if (c == std::string::npos) c = spec.size();
      std::string item = spec.substr(at, c - at);
      size_t eq = item.find('=');
      put(h(item.substr(0, eq)), item.substr(eq + 1));
      at = c + 1;
    }
  }
  auto vms = deviceMemories();
  {
    // +vmmode=<read first>:<tag bits>,... a port each, in order (foldsim_sim.json's vmem).
    std::string spec = arg("vmmode", ""), item;
    std::stringstream ss(spec);
    for (unsigned k = 0; std::getline(ss, item, ',') && k < vms.size(); k++) {
      auto c = item.find(':');
      vms[k].readFirst = atoi(item.substr(0, c).c_str()) != 0;
      vms[k].tw = c == std::string::npos ? 0 : atoi(item.substr(c + 1).c_str());
    }
  }
  long vmlo = atol(arg("vmlo", "1").c_str()), vmhi = atol(arg("vmhi", arg("vmlo", "1").c_str()).c_str());
  int vmfull = atoi(arg("vmfull", "0").c_str());
  auto vmDrive = [&](long cyc) {
    for (auto &m : vms) {
      if (m.free) put(m.free, rand() % 100 >= vmfull ? "40" : "0");
      m.answering = false;
      for (auto &[inst, p] : m.pending)
        if (cyc >= p.first) { m.answering = true; m.answered = inst; break; }
      put(m.rspValid, m.answering ? "1" : "0");
      if (m.answering) {
        char buf[24]; snprintf(buf, sizeof buf, "%llx", (unsigned long long)m.answered);
        put(m.rspInst, buf);
        put(m.rspData, toHex(m.pending[m.answered].second, m.dw));
      }
    }
  };
  auto vmTake = [&](long cyc) {
    for (auto &m : vms) {
      if (m.answering) m.pending.erase(m.answered);
      uint64_t low = m.tw ? (uint64_t(1) << (m.iw - m.tw)) - 1 : ~uint64_t(0);
      auto read = [&] {
        if (get(m.rdValid) == "0") return;
        uint64_t inst = num(get(m.rdInst)), key = (inst & low) << m.aw | num(get(m.rdRow));
        auto it = m.rows.find(key);
        m.pending[inst] = {cyc + vmlo + (vmhi > vmlo ? rand() % (vmhi - vmlo + 1) : 0),
                           it == m.rows.end() ? Word((m.dw + 63) / 64, 0) : it->second};
      };
      if (m.readFirst) read();
      if (get(m.wrValid) != "0") {
        uint64_t key = (num(get(m.wrInst)) & low) << m.aw | num(get(m.wrRow));
        Word data = fromHex(get(m.wrData), m.dw), mask = fromHex(get(m.wrMask), m.mw);
        Word &row = m.rows.try_emplace(key, Word((m.dw + 63) / 64, 0)).first->second;
        unsigned g = m.dw / m.mw;
        for (unsigned b = 0; b < m.dw; b++)
          if ((mask[b / g / 64] >> (b / g % 64)) & 1)
            row[b / 64] = (row[b / 64] & ~(uint64_t(1) << (b % 64))) | (data[b / 64] & (uint64_t(1) << (b % 64)));
      }
      if (!m.readFirst) read();
    }
  };
  long T = atol(arg("cycles", "0").c_str()), pause = atol(arg("pause", "-1").c_str());
  // +restore=<words>: a fresh simulator, held after its reset, is written with the words (the restore engine,
  // foldsim-snapshot-restore) and runs one target cycle with the hold input at 1 (its tokens zero, its outputs
  // discarded); its input tokens are then the stimulus' from +from=<F> on (state after F cycles restored).
  bool restoring = !arg("restore").empty();
  if (restoring && primes.empty()) { fprintf(stderr, "replay: +restore needs +prime=<the hold input>\n"); return 2; }
  long from = restoring ? atol(arg("from", "0").c_str()) : 0, base = restoring ? from - 1 : 0;
  long holdAt = atol(arg("hold_at", "-1").c_str());
  PortRef *profHold = h("prof_hold", false), *holdEn = nullptr, *holdHeld = nullptr, *holdFrames = nullptr;
  if (holdAt >= 0) {
    if (pause >= 0) { fprintf(stderr, "replay: +pause or +hold_at, not both\n"); return 2; }
    if (!adv || !profHold) { fprintf(stderr, "replay: +hold_at: no advance / prof_hold\n"); return 2; }
    holdEn = h("hold_at_enable"); holdHeld = h("hold_at_held"); holdFrames = h("hold_at_frames");
    char at[32];
    snprintf(at, sizeof at, "%016lx", (unsigned long)holdAt);
    put(holdEn, "1");
    put(h("hold_at_cycle"), at);
    pause = holdAt;
  }
  long settle = atol(arg("settle", "64").c_str());
  int stall = atoi(arg("stall", "0").c_str()), bubble = atoi(arg("bubble", "0").c_str());
  srand(atoi(arg("seed", "1").c_str()));
  Stim stim(arg("stim"));
  if (stim.size() < T) { fprintf(stderr, "replay: stimulus of %ld cycles\n", stim.size()); return 2; }
  unsigned iw = 0; for (auto &c : ins) iw += c.width;
  auto field = [&](const std::string &l, unsigned lo, unsigned width) {
    std::string hex;
    for (int d = int((width + 3) / 4) - 1; d >= 0; d--) {
      unsigned v = 0;
      for (unsigned b = 0; b < 4; b++) {
        unsigned bit = lo + d * 4 + b;
        if (bit >= lo + width || bit / 4 >= l.size()) continue;
        char c = l[l.size() - 1 - bit / 4];
        unsigned x = c <= '9' ? c - '0' : (c | 32) - 'a' + 10;
        v |= ((x >> (bit % 4)) & 1) << b;
      }
      hex += "0123456789abcdef"[v];
    }
    return hex;
  };
  // (Token n of a channel is target cycle base + n: with a restore, token 0 is the prime cycle.)
  std::vector<std::vector<std::string>> got(outs.size(), std::vector<std::string>(T));
  long limit = pause >= 0 && holdAt < 0 ? pause : T, cyc = 0, idle = 0, gap = 0, maxcyc = T * 4096 + 100000;
  bool paused = false;
  if (restoring && !groups.empty()) {
    fprintf(stderr, "replay: +restore with +spec: not supported (foldsim refuses --snapshot-restore with spec groups)\n");
    return 2;
  }
  // Bits, low first, and back to hex.
  auto bitsOf = [](const std::string &hex, unsigned width) {
    std::string b(width, '0');
    for (unsigned i = 0; i < width; i++)
      if (i / 4 < hex.size()) b[i] = char('0' + ((digit(hex[hex.size() - 1 - i / 4]) >> (i % 4)) & 1));
    return b;
  };
  auto hexOf = [](const std::string &b) {
    std::string out;
    for (int d = int((b.size() + 3) / 4) - 1; d >= 0; d--) {
      unsigned v = 0;
      for (unsigned k = 0; k < 4; k++) if (d * 4 + k < b.size() && b[d * 4 + k] == '1') v |= 1u << k;
      out += "0123456789abcdef"[v];
    }
    return out.empty() ? std::string("0") : out;
  };
  std::vector<unsigned> lo(ins.size());  // each input's lowest bit in a stimulus line (the first input at the top)
  { unsigned hi = iw; for (size_t i = 0; i < ins.size(); i++) { hi -= ins[i].width; lo[i] = hi; } }
  // A member's value with n fires before cycle t (low first): chunk n mod 2^D of its field at t.
  auto value = [&](size_t i, long t, long n) {
    unsigned w = ins[i].width >> depth;
    std::string b = bitsOf(field(stim[t >= 0 && t < T ? t : 0], lo[i], ins[i].width), ins[i].width);
    return b.substr(size_t(n % (1L << depth)) * w, w);
  };
  // A group's fire counts, as far as its select's tokens are known.
  auto learn = [&](Group &g) {
    while (g.before.size() <= g.sel.size()) {
      long s = long(g.before.size()) - 1;
      bool fire = g.sel[s] && value(g.valid, s, g.before[s])[0] == '1';
      g.before.push_back(g.before[s] + fire);
    }
  };
  // Whether input i's token of cycle t may be offered in host cycle x (a member: once the fires before t - D
  // are known; +late: held back after that on some tokens).
  auto may = [&](size_t i, long t, long x) {
    auto &c = ins[i];
    if (t >= limit || t >= T) return false;
    if (c.group >= 0 && t - long(depth) > long(groups[c.group].sel.size())) return false;
    if (late <= 0) return true;
    auto it = c.from.find(t);
    if (it == c.from.end()) it = c.from.emplace(t, x + (rand() % 100 < late ? 1 + rand() % lateMax : 0)).first;
    return x >= it->second;
  };
  // The token of input i for cycle t: a member's holds a value for each combination of the D fires before t.
  auto token = [&](size_t i, long t) -> std::string {
    auto &c = ins[i];
    if (restoring && c.n == 0) return std::string((c.width + 3) / 4, '0');  // (the prime cycle's: zero)
    if (c.group < 0) return field(stim[t >= 0 && t < T ? t : 0], lo[i], c.width);
    auto &g = groups[c.group];
    long known = t - long(depth);
    if (known > long(g.sel.size())) return std::string((c.width + 3) / 4, '0');  // (not offered yet)
    long n = known <= 0 ? 0 : g.before[known];
    std::string b;
    for (unsigned v = 0; v < (1u << depth); v++) b += value(i, t, n + __builtin_popcount(v));
    return hexOf(b);
  };
  // Every input's valid, soon and bits for host cycle x.
  auto offer = [&](long x) {
    for (size_t i = 0; i < ins.size(); i++) {
      auto &c = ins[i];
      long t = base + c.n;
      if (c.soon) {
        c.v = c.promised || (may(i, t, x) && rand() % 100 >= stall);
        // (The next token the host cycle after is this one or, taken now, the one after: both may be offered then.)
        c.promised = may(i, t, x + 1) && may(i, t + 1, x + 1) && rand() % 100 >= stall && rand() % 100 >= soonless;
        put(c.soon, c.promised ? "1" : "0");
      } else {
        c.v = may(i, t, x) && (rand() % 100 >= stall);
      }
      put(c.valid, c.v ? "1" : "0");
      put(c.bits, token(i, t));
    }
  };
  auto taken = [&](Chan &c) {
    c.n++;
    if (!c.from.empty()) c.from.erase(c.from.begin(), c.from.lower_bound(base + c.n));
  };
  // Every input withheld (a readout while the simulator is not held by itself): only a token announced the host
  // cycle before is still offered, until taken.
  auto withhold = [&]() {
    for (size_t i = 0; i < ins.size(); i++) {
      auto &c = ins[i];
      c.v = c.promised;
      c.promised = false;
      if (c.soon) put(c.soon, "0");
      put(c.valid, c.v ? "1" : "0");
      if (c.v) put(c.bits, token(i, base + c.n));
    }
  };
  put(rst, "1");
  auto done = [&](long upTo) { for (auto &c : outs) if (base + c.n < upTo) return false; return true; };
  auto tick = [&]() { put(clk, "0"); top->eval(); put(clk, "1"); top->eval(); };
  if (restoring) {
    // Held: no token offered, none taken, no advance.
    for (auto &c : ins) put(c.valid, "0");
    for (auto &c : primes) put(c.valid, "0");
    for (auto &c : outs) put(c.ready, "0");
    if (adv) put(adv, "0");
    tick(); tick();
    put(rst, "0");
    for (long k = 0; k < settle; k++) tick();
    std::vector<std::string> words;
    { std::ifstream f(arg("restore")); std::string w; while (f >> w) words.push_back(w); }
    PortRef *st = h("restore_start"), *vl = h("restore_valid"), *bt = h("restore_bits"), *rd = h("restore_ready"),
            *dn = h("restore_done");
    put(st, "1"); tick(); put(st, "0");
    size_t i = 0;
    long n = 0;
    for (; n < 100000000; n++) {
      put(vl, i < words.size() ? "1" : "0");
      put(bt, i < words.size() ? words[i] : "0");
      put(clk, "0"); top->eval();
      bool ready = get(rd) != "0";
      if (i >= words.size() && get(dn) != "0") break;
      put(clk, "1"); top->eval();
      if (i < words.size() && ready) i++;
    }
    put(vl, "0");
    printf("RESTORED %zu words in %ld host cycles\n", i, n);
  }
  // (A pause or hold not yet reached keeps the run going after the last output has left: with outputs early (a
  // design whose outputs are registers') every output of cycles below T can leave before frame T-1 has ended, and
  // the hold at F = T is taken only then. The frames below F need no input of cycle T or later.)
  if (pause > T) { fprintf(stderr, "replay: +pause / +hold_at %ld beyond the run's %ld cycles\n", pause, T); return 2; }
  while ((!done(T) || (pause >= 0 && !paused)) && cyc < maxcyc) {
    offer(cyc);
    for (auto &c : primes) {
      c.v = base + c.n < limit && (rand() % 100 >= stall);
      put(c.valid, c.v ? "1" : "0");
      put(c.bits, restoring && c.n == 0 ? "1" : "0");
    }
    for (auto &c : outs) { c.r = rand() % 100 >= stall; put(c.ready, c.r ? "1" : "0"); }
    // (prof_hold is of the simulator's registers: as the last edge left it. The kernel's advance & ~prof_hold.)
    if (adv) put(adv, rand() % 100 >= bubble && !(profHold && get(profHold) != "0") ? "1" : "0");
    vmDrive(cyc);
    put(clk, "0"); top->eval();
    if (cyc > 0) vmTake(cyc);
    bool moved = false;
    if (cyc > 0 || restoring) {
      for (auto &c : ins) if (c.v && get(c.ready) != "0") { taken(c); moved = true; }
      for (auto &c : primes) if (c.v && get(c.ready) != "0") { c.n++; moved = true; }
      for (auto &c : outs) if (c.r && get(c.valid) != "0") {
        long t = base + c.n;
        if (t >= from && t < T) got[&c - &outs[0]][t] = get(c.bits);
        // (A group's select: its fires known one cycle further.)
        for (auto &g : groups)
          if (&outs[g.select] == &c && long(g.sel.size()) == t) { g.sel.push_back(num(get(c.bits)) != 0); learn(g); }
        c.n++; moved = true;
      }
    }
    put(clk, "1"); top->eval();
    put(rst, "0");
    cyc++;
    // (Held: idle +settle host cycles and twice the longest stretch without a token seen before, so that a
    // frame that waits on device memory longer than +settle is not taken for a held one.)
    if (moved && !paused && !done(pause)) gap = std::max(gap, idle);
    idle = moved ? 0 : idle + 1;
    // (And no device memory read in flight: its answer is state, once in the simulator's read buffer.)
    bool reading = false;
    for (auto &m : vms) reading |= !m.pending.empty();
    if (pause >= 0 && !paused && done(pause) && idle >= settle && (holdAt < 0 || get(holdHeld) != "0") &&
        (vms.empty() || (idle > 2 * gap && !reading))) {
      put(clk, "0"); top->eval();
      if (holdAt >= 0) {
        unsigned long frames = strtoul(get(holdFrames).c_str(), nullptr, 16);
        if (frames != (unsigned long)holdAt) {
          printf("HOLD-MISMATCH: held with %lu frames started, not %ld\n", frames, holdAt);
          return 1;
        }
        printf("HELD at %lu frames\n", frames);
      }
      dumpAll(topScope, arg("dump"));
      if (!vms.empty()) {
        // (A device memory's rows: what a read issued now would answer; none is in flight once idle.)
        FILE *f = fopen(arg("dump").c_str(), "a");
        for (auto &m : vms)
          for (auto &[key, row] : m.rows) fprintf(f, "M %s %llu %s\n", m.name.c_str(), (unsigned long long)key, toHex(row, m.dw).c_str());
        fclose(f);
      }
      printf("PAUSED after %ld target cycles at host cycle %ld\n", pause, cyc);
      paused = true; limit = T;
      if (!arg("snap").empty() && !h("snap_valid", false)) {
        // The readout on the profile stream: its words as they come, until done and the stream is quiet.
        PortRef *st = h("snap_start"), *rd = h("prof_ready"), *vl = h("prof_valid"), *bt = h("prof_bits"), *dn = h("snap_done");
        FILE *f = fopen(arg("snap").c_str(), "w");
        long words = 0, n = 0, quiet = 0;
        put(rd, "1");
        for (; n < 100000000 && quiet < 64; n++) {
          put(st, n == 0 ? "1" : "0");
          if (holdAt >= 0) {
            // (Held by itself: the tokens and bubbles go on as before.)
            offer(cyc + n);
            for (auto &c : primes) {
              c.v = base + c.n < limit && (rand() % 100 >= stall);
              put(c.valid, c.v ? "1" : "0");
              put(c.bits, "0");
            }
            if (adv) put(adv, rand() % 100 >= bubble && get(profHold) == "0" ? "1" : "0");
          } else {
            withhold();
            for (auto &c : primes) put(c.valid, "0");
            if (adv) put(adv, "0");
          }
          for (auto &c : outs) put(c.ready, "0");
          put(clk, "0"); top->eval();
          for (auto &c : ins) if (c.v && get(c.ready) != "0") taken(c);
          for (auto &c : primes) if (holdAt >= 0 && c.v && get(c.ready) != "0") c.n++;
          bool v = get(vl) != "0";
          if (v) { fprintf(f, "%s\n", get(bt).c_str()); words++; }
          quiet = n > 1 && get(dn) != "0" && !v ? quiet + 1 : 0;
          put(clk, "1"); top->eval();
        }
        put(rd, "0");
        fclose(f);
        printf("READOUT %ld stream words in %ld host cycles\n", words, n);
      } else if (!arg("snap").empty()) {
        // The simulator's own readout (foldsim-snapshot-port), while it is held: its words, one a line.
        PortRef *st = h("snap_start"), *rd = h("snap_ready"), *vl = h("snap_valid"), *bt = h("snap_bits"), *dn = h("snap_done");
        withhold();
        for (auto &c : primes) put(c.valid, "0");
        for (auto &c : outs) put(c.ready, "0");
        if (adv) put(adv, "0");
        for (auto &m : vms) put(m.rspValid, "0");
        FILE *f = fopen(arg("snap").c_str(), "w");
        long words = 0, n = 0;
        put(rd, "1");
        for (; n < 100000000; n++) {
          put(st, n == 0 ? "1" : "0");
          put(clk, "0"); top->eval();
          // (A token announced before the hold, taken at this edge.)
          std::vector<Chan *> took;
          for (auto &c : ins) if (c.v && get(c.ready) != "0") took.push_back(&c);
          if (n > 0 && get(vl) != "0") { fprintf(f, "%s\n", get(bt).c_str()); words++; }
          if (n > 1 && get(dn) != "0") break;
          put(clk, "1"); top->eval();
          for (auto c : took) { taken(*c); c->v = false; put(c->valid, "0"); }
        }
        put(rd, "0");
        for (int k = 0; k < 16; k++) {
          std::vector<Chan *> took;
          for (auto &c : ins) if (c.v && get(c.ready) != "0") took.push_back(&c);
          put(clk, "1"); top->eval();
          for (auto c : took) { taken(*c); c->v = false; put(c->valid, "0"); }
          put(clk, "0"); top->eval();
        }
        fclose(f);
        printf("READOUT %ld words in %ld host cycles\n", words, n);
      }
      // (The hold let go: the run goes on.)
      if (holdAt >= 0) put(holdEn, "0");
    }
  }
  if (!done(T)) { printf("TIMEOUT after %ld host cycles\n", cyc); return 1; }
  if (pause >= 0 && !paused) { printf("TIMEOUT after %ld host cycles: not held at %ld\n", cyc, pause); return 1; }
  if (!arg("resolved").empty()) {
    // The design's stimulus of this run: each input its design width, a member the value its true fires chose.
    FILE *f = fopen(arg("resolved").c_str(), "w");
    long other = 0;  // cycles whose value of some member is not value 0 (a fire count not a multiple of 2^D)
    for (long t = 0; t < T; t++) {
      bool o = false;
      for (auto &g : groups) o |= long(g.before.size()) > t && g.before[t] % (1L << depth) != 0;
      other += o;
      std::string b;
      for (size_t i = ins.size(); i-- > 0;) {
        auto &c = ins[i];
        if (c.group < 0) { b += bitsOf(field(stim[t], lo[i], c.width), c.width); continue; }
        auto &g = groups[c.group];
        if (long(g.before.size()) <= t) { fprintf(stderr, "replay: +resolved: the fires before %ld unknown\n", t); return 2; }
        b += value(i, t, g.before[t]);
      }
      fprintf(f, "%s\n", hexOf(b).c_str());
    }
    fclose(f);
    long fires = 0;
    for (auto &g : groups) fires += g.before.size() > size_t(T) ? g.before[T] : g.before.back();
    printf("RESOLVED %ld cycles: %ld fires, %ld cycles whose offered value is not the first\n", T, fires, other);
  }
  if (!arg("dump_end").empty()) {
    // +dump_end=<file>: every register and memory once the run is over and the simulator has been idle
    // +settle host cycles (its state after +cycles target cycles).
    // (Its outputs taken meanwhile: a frame whose tokens cannot leave does not finish.)
    for (auto &c : ins) put(c.valid, "0");
    for (auto &c : primes) put(c.valid, "0");
    for (auto &c : outs) put(c.ready, "1");
    if (adv) put(adv, "1");
    for (long k = 0; k < settle; k++) tick();
    put(clk, "0"); top->eval();
    dumpAll(topScope, arg("dump_end"));
  }
  if (!arg("trace").empty()) {
    // (The cycles of the run: from +from on with a restore.)
    FILE *f = fopen(arg("trace").c_str(), "w");
    for (long t = from; t < T; t++) {
      std::string bits;
      for (size_t o = 0; o < outs.size(); o++) {
        std::string b;
        for (char c : got[o][t]) { unsigned x = c <= '9' ? c - '0' : (c | 32) - 'a' + 10; for (int k = 3; k >= 0; k--) b += char('0' + ((x >> k) & 1)); }
        bits += b.substr(b.size() - outs[o].width);
      }
      while (bits.size() % 4) bits = "0" + bits;
      std::string hex;
      for (size_t i = 0; i < bits.size(); i += 4) hex += "0123456789abcdef"[strtol(bits.substr(i, 4).c_str(), nullptr, 2)];
      fprintf(f, "%s\n", hex.c_str());
    }
    fclose(f);
  }
  printf("SIM %ld cycles in %ld host cycles, H %.2f\n", T, cyc, double(cyc) / T);
  return 0;
}
int main(int argc, char **argv) {
  Verilated::commandArgs(argc, argv);
  theArgs.assign(argv + 1, argv + argc);
  Verilated::traceEverOn(true);
  VTOP *top = new VTOP;
  bindPorts(top);
  std::string topName = std::string("TOP.") + arg("top");
  theTop = topName;
  vpiHandle topScope = vpi_handle_by_name((PLI_BYTE8 *)topName.c_str(), nullptr);
  if (!topScope) { fprintf(stderr, "replay: no scope %s (+top=<module>)\n", topName.c_str()); return 2; }
  top->eval();
  if (!arg("list").empty()) {
    FILE *f = fopen(arg("list").c_str(), "w");
    walk(topScope, "", [&](const std::string &n, vpiHandle h, bool mem) {
      if (mem)
        fprintf(f, "M %s %d %d %d\n", n.c_str(), vpi_get(vpiSize, vpi_handle_by_index(h, range(h, vpiLeftRange))),
                range(h, vpiLeftRange), range(h, vpiRightRange));
      else
        fprintf(f, "R %s %d\n", n.c_str(), vpi_get(vpiSize, h));
    });
    for (auto &m : deviceMemories())
      fprintf(f, "M %s %u 0 %llu\n", m.name.c_str(), m.dw, (unsigned long long)((uint64_t(1) << (m.iw + m.aw)) - 1));
    fclose(f);
    return 0;
  }
  if (!arg("classify").empty()) {
    // +classify=<file> +classified=<file>: the file's lines are `C <name>` (a name the model has not) and
    // `K <name>` (a register the model has). Written: one line per variable of the design that is state (a
    // value written to it alone is still there once the design has settled) and none of the K names': its
    // names among the C lines. (A name that follows another is a wire or the same variable.)
    std::ifstream in(arg("classify"));
    std::string kind, name;
    struct Var { std::string name; vpiHandle h; };
    std::vector<Var> cs, ks;
    while (in >> kind >> name) {
      vpiHandle h = vpi_handle_by_name((PLI_BYTE8 *)(topName + "." + name).c_str(), nullptr);
      if (h) (kind == "C" ? cs : ks).push_back({name, h});
    }
    auto flip = [](std::string h) { for (auto &c : h) c = "0123456789abcdef"[15 - digit(c)]; return h; };
    auto holds = [&](const Var &v, const std::function<void()> &during) {
      std::string was = get(v.h);
      put(v.h, flip(was)); top->eval();
      bool held = get(v.h) != was;
      if (held) during();
      put(v.h, was); top->eval();
      return held;
    };
    std::vector<Var> state;
    for (auto &c : cs) if (holds(c, [] {})) state.push_back(c);
    // The ones that are a register of the model under another name.
    std::vector<char> models(state.size(), 0);
    std::vector<std::string> was(state.size());
    for (auto &k : ks) {
      for (size_t i = 0; i < state.size(); i++) was[i] = get(state[i].h);
      holds(k, [&] { for (size_t i = 0; i < state.size(); i++) if (get(state[i].h) != was[i]) models[i] = 1; });
    }
    FILE *out = fopen(arg("classified").c_str(), "w");
    std::vector<char> done(state.size(), 0);
    for (size_t i = 0; i < state.size(); i++) {
      if (models[i] || done[i]) continue;
      for (size_t k = 0; k < state.size(); k++) was[k] = get(state[k].h);
      fprintf(out, "%s", state[i].name.c_str());
      holds(state[i], [&] {
        for (size_t k = i + 1; k < state.size(); k++)
          if (!models[k] && !done[k] && get(state[k].h) != was[k]) { done[k] = 1; fprintf(out, " %s", state[k].name.c_str()); }
      });
      fprintf(out, "\n");
    }
    fclose(out);
    printf("CLASSIFIED %zu names: %zu hold a value\n", cs.size(), state.size());
    return 0;
  }
  if (!arg("sim").empty()) return simulator(top, topName, topScope);
  auto ins = ports(arg("ins"), topName), outs = ports(arg("outs"), topName);
  PortRef *clk = portHandle(topName, arg("clock", "clk"));
  if (!clk) { fprintf(stderr, "replay: no clock\n"); return 2; }
  long from = atol(arg("from", "0").c_str()), cycles = atol(arg("cycles", "0").c_str());
  long preroll = atol(arg("preroll", "0").c_str()), vcdFrom = atol(arg("vcd_from", "0").c_str());
  long traceFrom = atol(arg("trace_from", "0").c_str());
  // +dump_at / +dump: one or several (comma separated, in the same order).
  std::vector<long> dumpAts;
  std::vector<std::string> dumps;
  {
    std::stringstream a(arg("dump_at", "-1")), f(arg("dump"));
    std::string x;
    while (std::getline(a, x, ',')) dumpAts.push_back(atol(x.c_str()));
    while (std::getline(f, x, ',')) dumps.push_back(x);
    if (dumpAts.size() > 1 && dumps.size() != dumpAts.size()) {
      fprintf(stderr, "replay: %zu +dump_at cycles, %zu +dump files\n", dumpAts.size(), dumps.size());
      return 2;
    }
    if (dumps.empty()) dumps.push_back("");
  }
  Stim stim(arg("stim"));
  if (stim.size() < from + cycles) { fprintf(stderr, "replay: stimulus of %ld cycles\n", stim.size()); return 2; }
  unsigned iw = 0; for (auto &p : ins) iw += p.width;
  // (A run of the stimulus's one line is driven once: only the harness drives the inputs.)
  size_t driven = SIZE_MAX;
  auto drive = [&](long t) {
    const size_t seg = stim.segment(t);
    if (seg == driven) return;
    driven = seg;
    // The line's digits, the first input at the top (foldsim_gate.py's layout).
    const std::string &l = stim[t];
    unsigned hi = iw;
    for (auto &p : ins) {
      unsigned lo = hi - p.width;
      std::string hex;
      for (int d = int((p.width + 3) / 4) - 1; d >= 0; d--) {
        unsigned v = 0;
        for (unsigned b = 0; b < 4; b++) {
          unsigned bit = lo + d * 4 + b;
          if (bit >= hi) continue;
          size_t digit = l.size() - 1 - bit / 4;
          if (bit / 4 >= l.size()) continue;
          char c = l[digit];
          unsigned x = c <= '9' ? c - '0' : (c | 32) - 'a' + 10;
          v |= ((x >> (bit % 4)) & 1) << b;
        }
        hex += "0123456789abcdef"[v];
      }
      put(p.h, hex);
      hi = lo;
    }
  };
  VerilatedVcdC *vcd = nullptr;
  if (!arg("vcd").empty()) { vcd = new VerilatedVcdC; top->trace(vcd, 99); vcd->open(arg("vcd").c_str()); }
  FILE *trace = arg("trace").empty() ? nullptr : fopen(arg("trace").c_str(), "w");
  // +probe=<file> +probe_out=<file> (C6's reference, foldsim_trace.py refgen --vpi): each line of the file a trace
  // record of an instance, tab separated: its line's head (class,copy,instance,path,record), its valid's name, then
  // field=<name> for each field; in each cycle run where the valid is 1, a line `<cycle>,<head>,<field>=<hex>;...`
  // (foldsim_trace.py decode's trace.csv) with the values before the cycle's edge.
  struct Probe { std::string head; vpiHandle valid; std::vector<std::pair<std::string, vpiHandle>> fields; };
  std::vector<Probe> probes;
  FILE *probeOut = nullptr;
  if (!arg("probe").empty()) {
    std::ifstream pf(arg("probe"));
    std::string line;
    long missing = 0;
    auto byName = [&](const std::string &n) {
      vpiHandle x = vpi_handle_by_name((PLI_BYTE8 *)(topName + "." + n).c_str(), nullptr);
      if (!x && missing++ < 10) fprintf(stderr, "replay: +probe: no %s\n", n.c_str());
      return x;
    };
    while (std::getline(pf, line)) {
      if (line.empty()) continue;
      std::vector<std::string> cols;
      std::stringstream ls(line);
      std::string col;
      while (std::getline(ls, col, '\t')) cols.push_back(col);
      if (cols.size() < 2) continue;
      Probe p{cols[0], byName(cols[1]), {}};
      for (size_t i = 2; i < cols.size(); i++) {
        size_t eq = cols[i].find('=');
        p.fields.push_back({cols[i].substr(0, eq), byName(cols[i].substr(eq + 1))});
      }
      probes.push_back(p);
    }
    if (missing) { fprintf(stderr, "replay: +probe: %ld names not in the design\n", missing); return 2; }
    probeOut = fopen(arg("probe_out").c_str(), "w");
    if (!probeOut) { fprintf(stderr, "replay: +probe needs +probe_out=<file>\n"); return 2; }
  }
  auto hexNum = [](std::string x) {
    for (auto &c : x) c = char(tolower(c));
    size_t z = x.find_first_not_of('0');
    return z == std::string::npos ? std::string("0") : x.substr(z);
  };
  unsigned ow = 0; for (auto &p : outs) ow += p.width;
  auto dump = [&](const std::string &file) { dumpAll(topScope, file); };
  // A folded pipeline's results still on their way at the snapshot (the load file's Q and F lines): its
  // last layer is given them, one at each edge its enable is on (`depth` of them), where its gate is on.
  // The enable: bits of registers (terms), or told by a first-layer bit (probe): a copy of the process
  // takes the edge with that bit inverted, and the bit comes out the same only where it is written.
  struct Force { unsigned j; std::vector<Bits> gates; Bits to; std::string hex; };
  struct Queue { unsigned depth = 0, done = 0; int mode = 0; std::vector<Bits> terms; Bits probe; std::vector<Force> forces; };
  std::map<std::string, Queue> queues;
  auto all = [&](const std::vector<Bits> &ts) { for (auto &x : ts) if (getRun(x) != "1") return false; return true; };
  auto cycle = [&](long t, bool record) {
    drive(t);
    put(clk, "0");
    top->eval();
    for (size_t i = 0; i < dumpAts.size(); i++) if (t == dumpAts[i]) dump(dumps[i]);
    if (record && probeOut)
      for (auto &p : probes) {
        if (hexNum(get(p.valid)) == "0") continue;
        fprintf(probeOut, "%ld,%s,", t, p.head.c_str());
        for (size_t i = 0; i < p.fields.size(); i++)
          fprintf(probeOut, "%s%s=%s", i ? ";" : "", p.fields[i].first.c_str(), hexNum(get(p.fields[i].second)).c_str());
        fprintf(probeOut, "\n");
      }
    if (record && trace && t >= traceFrom) {
      // The outputs concatenated, the first at the top, as one hex number.
      std::string bits;
      for (auto &p : outs) {
        std::string hx = get(p.h);
        std::string b;
        for (char c : hx) { unsigned x = c <= '9' ? c - '0' : (c | 32) - 'a' + 10; for (int k = 3; k >= 0; k--) b += char('0' + ((x >> k) & 1)); }
        bits += b.substr(b.size() - p.width);
      }
      while (bits.size() % 4) bits = "0" + bits;
      std::string hex;
      for (size_t i = 0; i < bits.size(); i += 4) hex += "0123456789abcdef"[strtol(bits.substr(i, 4).c_str(), nullptr, 2)];
      fprintf(trace, "%s\n", hex.c_str());
    }
    if (vcd && t >= vcdFrom) vcd->dump(vluint64_t(t) * 10);
    // Which queues' enables are on at this edge, and which of their results' gates.
    std::vector<Queue *> live, probing;
    for (auto &[id, q] : queues) if (q.done < q.depth) { live.push_back(&q); if (q.mode == 2) probing.push_back(&q); }
    std::vector<char> on(live.size(), 1);
    std::vector<const Force *> due;
    std::string probed;
    if (!probing.empty()) {
      int fd[2];
      if (pipe(fd)) { perror("replay: pipe"); exit(2); }
      fflush(nullptr);
      pid_t child = fork();
      if (child < 0) { perror("replay: fork"); exit(2); }
      if (child == 0) {
        std::string out;
        for (auto q : probing) putRun(q->probe, getRun(q->probe) == "1" ? "0" : "1");
        top->eval(); put(clk, "1"); top->eval();
        for (auto q : probing) out += getRun(q->probe);
        if (write(fd[1], out.data(), out.size()) != (ssize_t)out.size()) _exit(1);
        _exit(0);
      }
      close(fd[1]);
      probed.resize(probing.size());
      size_t n = 0;
      while (n < probed.size()) { ssize_t r = read(fd[0], &probed[n], probed.size() - n); if (r <= 0) break; n += r; }
      close(fd[0]);
      int status = 0; waitpid(child, &status, 0);
      if (n != probed.size() || status) { fprintf(stderr, "replay: the probing copy failed\n"); exit(2); }
    }
    for (size_t i = 0; i < live.size(); i++) {
      auto &q = *live[i];
      if (q.mode == 1) on[i] = all(q.terms);
      if (q.mode != 2 && on[i]) for (auto &f : q.forces) if (f.j == q.done && all(f.gates)) due.push_back(&f);
    }
    put(clk, "1");
    top->eval();
    size_t pi = 0;
    for (size_t i = 0; i < live.size(); i++) {
      auto &q = *live[i];
      if (q.mode == 2) {
        on[i] = getRun(q.probe)[0] == probed[pi++];
        if (on[i]) for (auto &f : q.forces) if (f.j == q.done) due.push_back(&f);
      }
    }
    for (auto f : due) putRun(f->to, f->hex);
    for (size_t i = 0; i < live.size(); i++) if (on[i]) live[i]->done++;
    if (!due.empty()) top->eval();
    if (vcd && t >= vcdFrom) vcd->dump(vluint64_t(t) * 10 + 5);
  };
  for (long t = 0; t < preroll; t++) cycle(t, false);
  if (!arg("load").empty()) {
    std::ifstream s(arg("load"));
    std::string line; long n = 0, missing = 0;
    // (Each value must still be there once the design has settled: a name that is no state does not hold it.)
    struct Check { Bits b; std::string hex, what; };
    std::vector<Check> checks;
    auto bitsOf = [&](std::istringstream &in, bool run) {
      std::string name; int index; Bits b;
      in >> name >> index >> b.lsb;
      if (run) in >> b.bits; else b.bits = 1;
      b.h = vpi_handle_by_name((PLI_BYTE8 *)(topName + "." + name).c_str(), nullptr);
      if (b.h && index >= 0) b.h = vpi_handle_by_index(b.h, index);
      if (!b.h && missing++ < 10) fprintf(stderr, "replay: no %s\n", name.c_str());
      return b;
    };
    while (std::getline(s, line)) {
      std::istringstream in(line);
      std::string kind, name, hex;
      if (!(in >> kind)) continue;
      if (kind == "R" || kind == "M") {
        int index = 0;
        in >> name;
        if (kind == "M") in >> index;
        in >> hex;
        vpiHandle h = vpi_handle_by_name((PLI_BYTE8 *)(topName + "." + name).c_str(), nullptr);
        if (h && kind == "M") h = vpi_handle_by_index(h, index);
        if (!h) { if (missing++ < 10) fprintf(stderr, "replay: no %s %s\n", kind.c_str(), name.c_str()); continue; }
        put(h, hex); n++;
        checks.push_back({Bits{h, 0, unsigned(vpi_get(vpiSize, h))}, hex, name});
      } else if (kind == "X") {
        // A register that addresses the memory's word of this value (the lowest such).
        std::string mem;
        in >> name >> mem >> hex;
        vpiHandle r = vpi_handle_by_name((PLI_BYTE8 *)(topName + "." + name).c_str(), nullptr);
        vpiHandle m = vpi_handle_by_name((PLI_BYTE8 *)(topName + "." + mem).c_str(), nullptr);
        if (!r || !m) { if (missing++ < 10) fprintf(stderr, "replay: no %s or %s\n", name.c_str(), mem.c_str()); continue; }
        auto num = [](std::string h) { size_t z = h.find_first_not_of('0'); h = z == std::string::npos ? "0" : h.substr(z); for (auto &c : h) c = tolower(c); return h; };
        int lo = std::min(range(m, vpiLeftRange), range(m, vpiRightRange)), hi = std::max(range(m, vpiLeftRange), range(m, vpiRightRange)), at = -1;
        for (int i = lo; i <= hi && at < 0; i++) if (num(get(vpi_handle_by_index(m, i))) == num(hex)) at = i;
        if (at < 0) { fprintf(stderr, "replay: no word of %s holds %s\n", mem.c_str(), hex.c_str()); missing++; continue; }
        char buf[32]; snprintf(buf, sizeof buf, "%x", at);
        put(r, buf); n++;
        checks.push_back({Bits{r, 0, unsigned(vpi_get(vpiSize, r))}, buf, name});
      } else if (kind == "B") {
        Bits b = bitsOf(in, true);
        in >> hex;
        if (b.h) { putRun(b, hex); n++; checks.push_back({b, hex, line}); }
      } else if (kind == "Q") {
        std::string id, mode; unsigned count = 0;
        in >> id;
        Queue &q = queues[id];
        in >> q.depth >> mode;
        q.mode = mode == "always" ? 0 : mode == "terms" ? 1 : 2;
        if (q.mode == 1) { in >> count; for (unsigned i = 0; i < count; i++) q.terms.push_back(bitsOf(in, false)); }
        if (q.mode == 2) q.probe = bitsOf(in, false);
      } else if (kind == "F") {
        std::string id; unsigned count = 0; Force f;
        in >> id >> f.j >> count;
        for (unsigned i = 0; i < count; i++) f.gates.push_back(bitsOf(in, false));
        f.to = bitsOf(in, true);
        in >> f.hex;
        queues[id].forces.push_back(f);
      }
    }
    top->eval();
    long lost = 0;
    auto num = [](std::string h) { size_t z = h.find_first_not_of('0'); h = z == std::string::npos ? "0" : h.substr(z); for (auto &c : h) c = tolower(c); return h; };
    for (auto &c : checks)
      if (num(getRun(c.b)) != num(c.hex) && lost++ < 10) fprintf(stderr, "replay: %s does not hold its value (no state of the design)\n", c.what.c_str());
    printf("LOADED %ld elements, %ld not found, %ld not held\n", n, missing, lost);
    if (missing || lost) return 3;
  }
  for (long t = from; t < from + cycles; t++) cycle(t, true);
  for (size_t i = 0; i < dumpAts.size(); i++)
    if (dumpAts[i] == from + cycles) { put(clk, "0"); top->eval(); dump(dumps[i]); }
  if (trace) fclose(trace);
  if (probeOut) fclose(probeOut);
  if (vcd) { vcd->close(); }
  printf("REPLAY cycles %ld..%ld\n", from, from + cycles - 1);
  top->final();
  return 0;
}
