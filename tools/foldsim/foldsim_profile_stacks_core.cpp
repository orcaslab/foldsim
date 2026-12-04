// foldsim_profile_stacks_core: the compiled reconstruction of foldsim_profile_stacks.py (--core compiled).
//
// The Python script stays the reference: it reads the ELF and DWARF, writes the program and the job to a file
// (write_core_input), runs this core on it, and prints the summary from the core's stats file. This core reads the
// trace CSV as Python's csv.DictReader does (the C engine's state machine, excel dialect, field limit 131072
// characters, UTF-8 with surrogateescape), refuses what the script refuses with the same message, rebuilds the
// stacks with the same rules, and writes the collapsed stacks, the calls CSV and the functions CSV byte for byte
// as the script does. Any difference from the script is a bug in this file.
//
//   foldsim_profile_stacks_core JOBFILE

#include <algorithm>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <string>
#include <sys/mman.h>
#include <sys/stat.h>
#include <tuple>
#include <unistd.h>
#include <unordered_map>
#include <vector>

namespace {

using u64 = uint64_t;
using u128 = unsigned __int128;

// ---- messages ------------------------------------------------------------------------------------------------
// Python prints a str to stderr with errors="backslashreplace": a byte the UTF-8 decoder escaped (surrogateescape)
// shows as \udcXX.
bool utf8Seq(const unsigned char *p, size_t n, size_t &len) {
  unsigned c = p[0];
  if (c < 0x80) { len = 1; return true; }
  if (c >= 0xC2 && c <= 0xDF) {
    if (n >= 2 && (p[1] & 0xC0) == 0x80) { len = 2; return true; }
    return false;
  }
  if (c >= 0xE0 && c <= 0xEF) {
    if (n < 3 || (p[1] & 0xC0) != 0x80 || (p[2] & 0xC0) != 0x80) return false;
    if (c == 0xE0 && p[1] < 0xA0) return false;   // overlong
    if (c == 0xED && p[1] >= 0xA0) return false;  // surrogates
    len = 3;
    return true;
  }
  if (c >= 0xF0 && c <= 0xF4) {
    if (n < 4 || (p[1] & 0xC0) != 0x80 || (p[2] & 0xC0) != 0x80 || (p[3] & 0xC0) != 0x80) return false;
    if (c == 0xF0 && p[1] < 0x90) return false;
    if (c == 0xF4 && p[1] >= 0x90) return false;
    len = 4;
    return true;
  }
  return false;
}

bool validUtf8(const std::string &s) {
  const auto *p = reinterpret_cast<const unsigned char *>(s.data());
  size_t i = 0, n = s.size(), len;
  while (i < n) {
    if (!utf8Seq(p + i, n - i, len)) return false;
    i += len;
  }
  return true;
}

std::string shown(const std::string &s) {
  std::string out;
  const auto *p = reinterpret_cast<const unsigned char *>(s.data());
  size_t i = 0, n = s.size(), len;
  while (i < n) {
    if (utf8Seq(p + i, n - i, len)) {
      out.append(s, i, len);
      i += len;
    } else {
      char b[8];
      snprintf(b, sizeof b, "\\udc%02x", p[i]);
      out += b;
      i += 1;
    }
  }
  return out;
}

[[noreturn]] void fail(const std::string &msg) {
  std::string m = "foldsim-stacks: " + shown(msg) + "\n";
  fwrite(m.data(), 1, m.size(), stderr);
  exit(1);
}

std::string dec(u128 v) {
  if (!v) return "0";
  char b[48];
  int k = 47;
  b[k] = 0;
  while (v) {
    b[--k] = char('0' + int(v % 10));
    v /= 10;
  }
  return std::string(b + k);
}

// ---- the job file --------------------------------------------------------------------------------------------
struct In {
  const unsigned char *p, *e;
  void need(size_t n) {
    if (size_t(e - p) < n) fail("the core's job file is cut short");
  }
  unsigned u8() { need(1); return *p++; }
  uint32_t u32() { need(4); uint32_t v; memcpy(&v, p, 4); p += 4; return v; }
  u64 u64v() { need(8); u64 v; memcpy(&v, p, 8); p += 8; return v; }
  std::string str() { uint32_t n = u32(); need(n); std::string s(reinterpret_cast<const char *>(p), n); p += n; return s; }
};

struct Text { u64 s, e; std::string b; };
struct Level { std::string label, name; };

struct Job {
  int elfclass, rules, inl, lines, merge, hasEnd;
  u64 endCycle;
  std::string trace, cycleCol, pcCol, outCollapsed, outCalls, outFunctions, outStats, outStacks, noSeg;
  std::vector<std::string> ctxCols;
  std::vector<Text> text;
  std::vector<u64> starts, ends;
  std::vector<std::string> names;
  std::vector<std::vector<Level>> segs;
  std::vector<u64> ivLo, ivHi;
  std::vector<int> ivSeg;
  bool frames() const { return inl || lines; }
};

std::string readFile(const char *path) {
  FILE *f = fopen(path, "rb");
  if (!f) fail(std::string("cannot read the core's job ") + path + ": " + strerror(errno));
  std::string s;
  char buf[1 << 16];
  size_t n;
  while ((n = fread(buf, 1, sizeof buf, f)) > 0) s.append(buf, n);
  fclose(f);
  return s;
}

Job readJob(const std::string &data) {
  In in{reinterpret_cast<const unsigned char *>(data.data()),
        reinterpret_cast<const unsigned char *>(data.data()) + data.size()};
  static const char magic[] = "FSSTACKS1\n";
  in.need(10);
  if (memcmp(in.p, magic, 10)) fail("the core's job file is not one (a core of another version?)");
  in.p += 10;
  Job j;
  j.elfclass = in.u8(); j.rules = in.u8(); j.inl = in.u8(); j.lines = in.u8(); j.merge = in.u8();
  j.hasEnd = in.u8(); j.endCycle = in.u64v();
  j.trace = in.str();
  for (uint32_t n = in.u32(), k = 0; k < n; k++) j.ctxCols.push_back(in.str());
  j.cycleCol = in.str(); j.pcCol = in.str();
  j.outCollapsed = in.str(); j.outCalls = in.str(); j.outFunctions = in.str(); j.outStats = in.str();
  j.outStacks = in.str();
  for (uint32_t n = in.u32(), k = 0; k < n; k++) {
    Text t;
    t.s = in.u64v(); t.e = in.u64v();
    in.need(t.e - t.s);
    t.b.assign(reinterpret_cast<const char *>(in.p), t.e - t.s);
    in.p += t.e - t.s;
    j.text.push_back(std::move(t));
  }
  for (uint32_t n = in.u32(), k = 0; k < n; k++) {
    j.starts.push_back(in.u64v()); j.ends.push_back(in.u64v()); j.names.push_back(in.str());
  }
  for (uint32_t n = in.u32(), k = 0; k < n; k++) {
    std::vector<Level> lv;
    for (uint32_t m = in.u32(), i = 0; i < m; i++) { Level l; l.label = in.str(); l.name = in.str(); lv.push_back(l); }
    j.segs.push_back(std::move(lv));
  }
  for (uint32_t n = in.u32(), k = 0; k < n; k++) {
    j.ivLo.push_back(in.u64v()); j.ivHi.push_back(in.u64v()); j.ivSeg.push_back(int(in.u32()));
  }
  j.noSeg = in.str();
  return j;
}

// ---- the program ---------------------------------------------------------------------------------------------
enum Kind { CALL, RET, JUMP, SWAP, OTHER, UNKNOWN };

struct Prog {
  const Job &j;
  explicit Prog(const Job &job) : j(job) {}
  int function(u64 pc) const {
    auto it = std::upper_bound(j.starts.begin(), j.starts.end(), pc);
    if (it == j.starts.begin()) return -1;
    size_t i = size_t(it - j.starts.begin()) - 1;
    return pc < j.ends[i] ? int(i) : -1;
  }
  const std::string &name(int i) const {
    static const std::string none = "[no symbol]";
    return i >= 0 ? j.names[size_t(i)] : none;
  }
  bool isEntry(int f, u64 pc) const { return f >= 0 && j.starts[size_t(f)] == pc; }
  const unsigned char *fetch(u64 pc, u64 n) const {
    for (const auto &t : j.text)
      if (t.s <= pc && t.e >= n && pc <= t.e - n)
        return reinterpret_cast<const unsigned char *>(t.b.data()) + (pc - t.s);
    return nullptr;
  }
  static bool link(unsigned r) { return r == 1 || r == 5; }
  Kind riscv(u64 pc) const {
    const unsigned char *b = fetch(pc, 2);
    if (!b) return UNKNOWN;
    unsigned h = unsigned(b[0]) | unsigned(b[1]) << 8;
    if ((h & 3) != 3) {
      unsigned op = h & 3, f3 = h >> 13;
      if (op == 1 && f3 == 1 && j.elfclass == 1) return CALL;
      if (op == 1 && f3 == 5) return JUMP;
      if (op == 2 && f3 == 4 && ((h >> 2) & 0x1F) == 0) {
        unsigned rs1 = (h >> 7) & 0x1F;
        if (rs1 == 0) return OTHER;
        if ((h >> 12) & 1) return rs1 == 5 ? SWAP : CALL;
        return link(rs1) ? RET : JUMP;
      }
      return OTHER;
    }
    const unsigned char *w = fetch(pc, 4);
    if (!w) return UNKNOWN;
    uint32_t ins = uint32_t(w[0]) | uint32_t(w[1]) << 8 | uint32_t(w[2]) << 16 | uint32_t(w[3]) << 24;
    unsigned opcode = ins & 0x7F, rd = (ins >> 7) & 0x1F, rs1 = (ins >> 15) & 0x1F;
    if (opcode == 0x6F) return link(rd) ? CALL : JUMP;
    if (opcode == 0x67 && ((ins >> 12) & 7) == 0) {
      bool rdl = link(rd), rsl = link(rs1);
      if (rdl && rsl && rd != rs1) return SWAP;
      if (rdl) return CALL;
      if (rsl) return RET;
      return JUMP;
    }
    return OTHER;
  }
  Kind kind(u64 pc) const { return j.rules == 0 ? riscv(pc) : UNKNOWN; }
  int seg(u64 pc) const {
    auto it = std::upper_bound(j.ivLo.begin(), j.ivLo.end(), pc);
    if (it == j.ivLo.begin()) return -1;
    size_t i = size_t(it - j.ivLo.begin()) - 1;
    return pc < j.ivHi[i] ? j.ivSeg[i] : -1;
  }
};

// ---- numbers as Python's int(v, base) reads an ASCII string --------------------------------------------------
enum NumRes { NUM_OK, NUM_BAD, NUM_RANGE };

bool isAscii(const std::string &s) {
  for (unsigned char c : s)
    if (c >= 0x80) return false;
  return true;
}

int digitOf(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'z') return c - 'a' + 10;
  if (c >= 'A' && c <= 'Z') return c - 'A' + 10;
  return 99;
}

NumRes pyInt(const std::string &v, int base, u64 &out) {
  if (!isAscii(v)) return NUM_BAD;
  static const char ws[] = " \t\n\v\f\r";
  size_t b = 0, e = v.size();
  while (b < e && strchr(ws, v[b]) && v[b]) b++;
  while (e > b && strchr(ws, v[e - 1]) && v[e - 1]) e--;
  if (b == e) return NUM_BAD;
  bool neg = false;
  if (v[b] == '+' || v[b] == '-') { neg = v[b] == '-'; b++; }
  if (b == e) return NUM_BAD;
  bool prefix = false;
  int bs = base;
  if (b + 1 < e && v[b] == '0') {
    char x = char(v[b + 1] | 0x20);
    if ((base == 0 || base == 16) && x == 'x') { bs = 16; prefix = true; }
    else if (base == 0 && x == 'o') { bs = 8; prefix = true; }
    else if (base == 0 && x == 'b') { bs = 2; prefix = true; }
  }
  if (bs == 0) bs = 10;
  bool zeroOnly = base == 0 && !prefix && v[b] == '0';     // base 0: a leading 0 allows only zeros
  if (prefix) {
    b += 2;
    if (b < e && v[b] == '_') b++;                         // "0x_1"
  }
  if (b == e) return NUM_BAD;
  u128 val = 0;
  bool over = false, prevUnder = false, any = false;
  for (size_t i = b; i < e; i++) {
    char c = v[i];
    if (c == '_') {
      if (prevUnder || !any) return NUM_BAD;
      prevUnder = true;
      continue;
    }
    int d = digitOf(c);
    if (d >= bs) return NUM_BAD;
    if (zeroOnly && d != 0) return NUM_BAD;
    prevUnder = false;
    any = true;
    if (!over) {
      val = val * u128(bs) + u128(d);
      if (val >> 64) over = true;
    }
  }
  if (prevUnder || !any) return NUM_BAD;
  if (over || (neg && val)) return NUM_RANGE;
  out = u64(val);
  return NUM_OK;
}

// ---- the CSV reader (CPython's _csv.c, excel dialect, strict off) ----------------------------------------------
struct Csv {
  const char *p, *e;
  std::string path;
  Csv(const char *b, const char *end, const std::string &pth) : p(b), e(end), path(pth) {}
  enum St { START_RECORD, START_FIELD, IN_FIELD, IN_QUOTED_FIELD, QUOTE_IN_QUOTED_FIELD, EAT_CRNL };
  std::vector<std::string> fields;
  std::string field;
  size_t fieldChars = 0;
  bool eof() const { return p >= e; }

  void addChar(const char *c, size_t len) {
    if (fieldChars >= 131072) fail(path + ": field larger than field limit (131072)");
    field.append(c, len);
    fieldChars++;
  }
  void save() {
    fields.push_back(std::move(field));
    field.clear();
    fieldChars = 0;
  }
  // The next row (false at the end); an empty line gives an empty row.
  bool row() {
    fields.clear();
    field.clear();
    fieldChars = 0;
    if (p >= e) return false;
    // Fast path: a line with no quote and no \r but one right before its \n, shorter than the field limit, is its
    // fields split at commas (the state machine gives exactly that); an empty line is an empty row.
    {
      const char *eol = static_cast<const char *>(memchr(p, '\n', size_t(e - p)));
      const char *end = eol ? eol : e;
      if (eol && end > p && end[-1] == '\r') end--;
      size_t n = size_t(end - p);
      if (n < 131072 && !memchr(p, '"', n) && !memchr(p, '\r', n)) {
        if (n) {
          const char *b = p;
          while (true) {
            const char *c = static_cast<const char *>(memchr(b, ',', size_t(end - b)));
            fields.emplace_back(b, size_t((c ? c : end) - b));
            if (!c) break;
            b = c + 1;
          }
        }
        p = eol ? eol + 1 : e;
        return true;
      }
    }
    St st = START_RECORD;
    while (true) {
      if (p >= e) {                                       // end of data inside a quoted field (strict off: kept)
        if (!field.empty() || st == IN_QUOTED_FIELD) save();
        return true;
      }
      // One line: up to and including \n, \r\n or a lone \r; then the EOL pseudo-character.
      while (p < e) {
        unsigned char c = static_cast<unsigned char>(*p);
        size_t len = 1;
        if (c >= 0x80 && !utf8Seq(reinterpret_cast<const unsigned char *>(p), size_t(e - p), len)) len = 1;
        const char *cp = p;
        p += len;
        bool endLine = false;
        if (c == '\n') endLine = true;
        else if (c == '\r') endLine = !(p < e && *p == '\n');
        process(st, c, cp, len);
        if (endLine) break;
      }
      process(st, 0x100, nullptr, 0);                     // EOL
      if (st == START_RECORD) return true;
    }
  }
  void process(St &st, unsigned c, const char *cp, size_t len) {
    const unsigned EOL = 0x100;
    switch (st) {
    case START_RECORD:
      if (c == EOL) return;
      if (c == '\n' || c == '\r') { st = EAT_CRNL; return; }
      st = START_FIELD;
      [[fallthrough]];
    case START_FIELD:
      if (c == '\n' || c == '\r' || c == EOL) { save(); st = c == EOL ? START_RECORD : EAT_CRNL; }
      else if (c == '"') st = IN_QUOTED_FIELD;
      else if (c == ',') save();
      else { addChar(cp, len); st = IN_FIELD; }
      return;
    case IN_FIELD:
      if (c == '\n' || c == '\r' || c == EOL) { save(); st = c == EOL ? START_RECORD : EAT_CRNL; }
      else if (c == ',') { save(); st = START_FIELD; }
      else addChar(cp, len);
      return;
    case IN_QUOTED_FIELD:
      if (c == EOL) return;
      if (c == '"') st = QUOTE_IN_QUOTED_FIELD;
      else addChar(cp, len);
      return;
    case QUOTE_IN_QUOTED_FIELD:
      if (c == '"') { addChar(cp, len); st = IN_QUOTED_FIELD; }
      else if (c == ',') { save(); st = START_FIELD; }
      else if (c == '\n' || c == '\r' || c == EOL) { save(); st = c == EOL ? START_RECORD : EAT_CRNL; }
      else { addChar(cp, len); st = IN_FIELD; }
      return;
    case EAT_CRNL:
      if (c == '\n' || c == '\r') return;
      if (c == EOL) { st = START_RECORD; return; }
      fail(path + ": new-line character seen in unquoted field - do you need to open the file with newline=''?");
    }
  }
};

// ---- reconstruction ------------------------------------------------------------------------------------------
struct KeyHash {
  size_t operator()(const std::tuple<int, int, int, int> &k) const {
    u64 h = u64(uint32_t(std::get<0>(k))) * 0x9E3779B97F4A7C15ull;
    h ^= u64(uint32_t(std::get<1>(k))) + 0x7F4A7C159E3779B9ull + (h << 6) + (h >> 2);
    h ^= u64(uint32_t(std::get<2>(k))) + 0x94D049BB133111EBull + (h << 6) + (h >> 2);
    h ^= u64(uint32_t(std::get<3>(k))) + 0xBF58476D1CE4E5B9ull + (h << 6) + (h >> 2);
    return size_t(h);
  }
};
struct PairHash {
  size_t operator()(const std::tuple<int, int, int> &k) const {
    u64 h = u64(uint32_t(std::get<0>(k))) * 0x9E3779B97F4A7C15ull;
    h ^= u64(uint32_t(std::get<1>(k))) + 0x7F4A7C159E3779B9ull + (h << 6) + (h >> 2);
    h ^= u64(uint32_t(std::get<2>(k))) + 0x94D049BB133111EBull + (h << 6) + (h >> 2);
    return size_t(h);
  }
};

struct Ctx {
  std::string name;
  std::vector<int> stack, sites, prefix;   // prefix[i]: the trie node of the complete levels below level i
  std::vector<u64> enter;
  bool hasLast = false;
  u64 lastCycle = 0, lastPc = 0;
  int keyId = -1, keySeg = -2;
};

struct Call { int ctx, f, depth; u64 t0; u128 t1; bool closed; };

struct Stacks {
  const Job &j;
  Prog prog;
  bool frames;
  std::vector<Ctx> ctx;
  std::unordered_map<std::string, int> ctxIndex;
  // Trie of complete levels (function, call-site segment): node 0 is the empty prefix.
  std::vector<std::tuple<int, int, int>> nodes{{-1, -1, -1}};      // (parent, function, site)
  std::unordered_map<std::tuple<int, int, int>, int, PairHash> nodeIndex;
  // Stack keys: (context, prefix node, top function, top segment) -> id; counts per id.
  std::vector<std::tuple<int, int, int, int>> keys;
  std::unordered_map<std::tuple<int, int, int, int>, int, KeyHash> keyIndex;
  std::vector<u128> counts;
  std::vector<Call> calls;
  bool keepCalls;
  std::vector<std::pair<std::string, u64>> resyncs;
  u64 records = 0, noDwarf = 0;
  int lastCtx = -1;
  std::unordered_map<u64, int> fcache, scache;
  std::unordered_map<u64, Kind> kcache;

  Stacks(const Job &job, bool keep) : j(job), prog(job), frames(job.frames()), keepCalls(keep) {}

  int node(int parent, int f, int site) {
    auto k = std::make_tuple(parent, f, site);
    auto it = nodeIndex.find(k);
    if (it != nodeIndex.end()) return it->second;
    int id = int(nodes.size());
    nodes.push_back(k);
    nodeIndex.emplace(k, id);
    return id;
  }
  int segOf(u64 pc) {
    auto it = scache.find(pc);
    if (it != scache.end()) return it->second;
    int s = prog.seg(pc);
    scache.emplace(pc, s);
    return s;
  }
  void resync(const char *why) {
    for (auto &r : resyncs)
      if (r.first == why) { r.second++; return; }
    resyncs.emplace_back(why, 1);
  }
  void push(Ctx &c, int f, u64 cycle, bool site = false) {
    if (frames && site && !c.stack.empty()) c.sites.back() = segOf(c.lastPc);
    int pre = 0;
    if (!c.stack.empty()) pre = node(c.prefix.back(), c.stack.back(), c.sites.back());
    c.stack.push_back(f);
    c.enter.push_back(cycle);
    c.sites.push_back(-1);
    c.prefix.push_back(pre);
    c.keyId = -1;
  }
  void pop(int ci, Ctx &c, u64 cycle) {
    int f = c.stack.back();
    u64 t = c.enter.back();
    c.stack.pop_back(); c.enter.pop_back(); c.sites.pop_back(); c.prefix.pop_back();
    if (keepCalls) calls.push_back({ci, f, int(c.stack.size()), t, cycle, true});
    c.keyId = -1;
  }
  bool onStack(const Ctx &c, int f) { return std::find(c.stack.begin(), c.stack.end(), f) != c.stack.end(); }
  void resyncTo(int ci, Ctx &c, int f, u64 cycle, const char *why, bool site) {
    resync(why);
    if (onStack(c, f)) {
      while (c.stack.back() != f) pop(ci, c, cycle);
    } else {
      push(c, f, cycle, site);
    }
  }
  int key(int ci, Ctx &c) {
    int top = frames ? segOf(c.lastPc) : -1;
    if (c.keyId >= 0 && c.keySeg == top) return c.keyId;
    auto k = std::make_tuple(ci, c.prefix.back(), c.stack.back(), top);
    auto it = keyIndex.find(k);
    int id;
    if (it != keyIndex.end()) id = it->second;
    else {
      id = int(keys.size());
      keys.push_back(k);
      keyIndex.emplace(k, id);
      counts.push_back(0);
    }
    c.keyId = id;
    c.keySeg = top;
    return id;
  }
  int fn(u64 pc) {
    auto it = fcache.find(pc);
    if (it != fcache.end()) return it->second;
    int f = prog.function(pc);
    fcache.emplace(pc, f);
    return f;
  }
  Kind kindAt(u64 pc) {
    auto it = kcache.find(pc);
    if (it != kcache.end()) return it->second;
    Kind k = prog.kind(pc);
    kcache.emplace(pc, k);
    return k;
  }

  void record(const std::string &cname, u64 cycle, u64 pc) {
    records++;
    int ci;
    if (lastCtx >= 0 && ctx[size_t(lastCtx)].name == cname) {
      ci = lastCtx;
    } else {
      auto it = ctxIndex.find(cname);
      if (it == ctxIndex.end()) {
        ci = int(ctx.size());
        ctxIndex.emplace(cname, ci);
        ctx.emplace_back();
        ctx.back().name = cname;
      } else {
        ci = it->second;
      }
    }
    lastCtx = ci;
    Ctx &c = ctx[size_t(ci)];
    if (c.hasLast) {
      if (cycle < c.lastCycle)
        fail("context " + cname + ": cycle " + dec(cycle) + " after " + dec(c.lastCycle) + " (records out of order)");
      counts[size_t(key(ci, c))] += cycle - c.lastCycle;
    }
    int f = fn(pc);
    if (frames && segOf(pc) < 0) noDwarf++;
    if (c.stack.empty()) {
      push(c, f, cycle);
    } else {
      int top = c.stack.back();
      Kind kind = kindAt(c.lastPc);
      if (kind == CALL) {
        push(c, f, cycle, true);
      } else if (kind == RET) {
        pop(ci, c, cycle);
        if (c.stack.empty()) {
          push(c, f, cycle);
          resync("return past the outermost frame");
        } else if (c.stack.back() != f) {
          resyncTo(ci, c, f, cycle, "return to a function not below on the stack", false);
        }
      } else if (kind == SWAP) {
        pop(ci, c, cycle);
        push(c, f, cycle);
      } else if (f != top) {
        if (kind == JUMP) {
          pop(ci, c, cycle);
          push(c, f, cycle);
        } else if (kind == UNKNOWN) {
          if (prog.isEntry(f, pc)) {
            push(c, f, cycle, true);
          } else if (onStack(c, f)) {
            while (c.stack.back() != f) pop(ci, c, cycle);
          } else {
            pop(ci, c, cycle);
            push(c, f, cycle);
          }
        } else {
          resyncTo(ci, c, f, cycle, "control left a function without a jump", true);
        }
      }
    }
    c.hasLast = true;
    c.lastCycle = cycle;
    c.lastPc = pc;
  }

  void finish() {
    for (size_t ci = 0; ci < ctx.size(); ci++) {
      Ctx &c = ctx[ci];
      u128 endv = j.hasEnd ? u128(j.endCycle) : u128(c.lastCycle) + 1;
      if (endv < c.lastCycle)
        fail("--end-cycle " + dec(endv) + " is before context " + c.name + "'s last record " + dec(c.lastCycle));
      counts[size_t(key(int(ci), c))] += endv - c.lastCycle;
      while (!c.stack.empty()) {
        int f = c.stack.back();
        u64 t = c.enter.back();
        c.stack.pop_back(); c.enter.pop_back(); c.sites.pop_back(); c.prefix.pop_back();
        if (keepCalls) calls.push_back({int(ci), f, int(c.stack.size()), t, endv, false});
      }
    }
  }

  // The levels of a stack key, outermost first: (label, name) of every frame.
  void levelsOf(int keyId, std::vector<std::pair<const std::string *, const std::string *>> &out,
                std::vector<std::string> &own) {
    auto [ci, pre, topf, topseg] = keys[size_t(keyId)];
    (void)ci;
    std::vector<std::pair<int, int>> lv;                   // (function, segment)
    lv.emplace_back(topf, topseg);
    for (int n = pre; n != 0; n = std::get<0>(nodes[size_t(n)]))
      lv.emplace_back(std::get<1>(nodes[size_t(n)]), std::get<2>(nodes[size_t(n)]));
    std::reverse(lv.begin(), lv.end());
    out.clear();
    own.clear();
    own.reserve(lv.size());
    for (auto [f, s] : lv) {
      const std::string &nm = prog.name(f);
      if (!frames) {
        out.emplace_back(&nm, &nm);
        continue;
      }
      if (s < 0) {
        own.push_back(nm + j.noSeg);
        out.emplace_back(&own.back(), &nm);
        continue;
      }
      const auto &levels = j.segs[size_t(s)];
      own.push_back(nm + levels[0].label);
      out.emplace_back(&own.back(), &nm);
      for (size_t k = 1; k < levels.size(); k++) out.emplace_back(&levels[k].label, &levels[k].name);
    }
  }
};

// ---- outputs -------------------------------------------------------------------------------------------------
struct Out {
  FILE *f;
  std::string path;
  std::string buf;
  explicit Out(const std::string &p) : path(p) {
    f = fopen(p.c_str(), "wb");
    if (!f) fail("cannot write " + p + ": " + strerror(errno));
  }
  void flush() {
    if (!buf.empty() && fwrite(buf.data(), 1, buf.size(), f) != buf.size()) fail("cannot write " + path + ": " + strerror(errno));
    buf.clear();
  }
  void put(const std::string &s) {
    buf += s;
    if (buf.size() > (1 << 20)) flush();
  }
  void close() {
    flush();
    if (fclose(f)) fail("cannot write " + path + ": " + strerror(errno));
  }
};

// csv.writer, QUOTE_MINIMAL, lineterminator \r\n.
std::string csvField(const std::string &s) {
  if (s.find_first_of(",\"\r\n") == std::string::npos) return s;
  std::string o = "\"";
  for (char c : s) {
    if (c == '"') o += '"';
    o += c;
  }
  return o + "\"";
}

void csvRow(Out &o, const std::vector<std::string> &fs) {
  std::string line;
  for (size_t i = 0; i < fs.size(); i++) {
    if (i) line += ',';
    line += csvField(fs[i]);
  }
  line += "\r\n";
  o.put(line);
}

// The collapsed stacks to `path` (FlameGraph's format) and, for the script's SVG, to `stacks` as
// "<cycles> <bytes>\n<stack>\n" per stack (a context name may hold a newline).
u128 writeCollapsed(Stacks &st, const std::string &path, const std::string &stacks) {
  std::unordered_map<std::string, u128> agg;
  std::vector<std::pair<const std::string *, const std::string *>> lv;
  std::vector<std::string> own;
  u128 total = 0;
  for (size_t k = 0; k < st.keys.size(); k++) {
    u128 n = st.counts[k];
    if (!n) continue;
    total += n;
    if (path.empty() && stacks.empty()) continue;
    st.levelsOf(int(k), lv, own);
    std::string s;
    if (!st.j.merge) s = st.ctx[size_t(std::get<0>(st.keys[k]))].name;
    for (size_t i = 0; i < lv.size(); i++) {
      if (i || !st.j.merge) s += ';';
      s += *lv[i].first;
    }
    agg[s] += n;
  }
  std::vector<const std::pair<const std::string, u128> *> rows;
  rows.reserve(agg.size());
  for (auto &kv : agg) rows.push_back(&kv);
  std::sort(rows.begin(), rows.end(), [](auto *a, auto *b) { return a->first < b->first; });
  if (!path.empty()) {
    Out o(path);
    for (auto *r : rows) o.put(r->first + " " + dec(r->second) + "\n");
    o.close();
  }
  if (!stacks.empty()) {
    Out o(stacks);
    for (auto *r : rows) o.put(dec(r->second) + " " + std::to_string(r->first.size()) + "\n" + r->first + "\n");
    o.close();
  }
  return total;
}

// Rank of each context in byte order of its name (Python's order for UTF-8 text).
std::vector<int> ctxRanks(const Stacks &st) {
  std::vector<int> idx(st.ctx.size()), rank(st.ctx.size());
  for (size_t i = 0; i < idx.size(); i++) idx[i] = int(i);
  std::sort(idx.begin(), idx.end(), [&](int a, int b) { return st.ctx[size_t(a)].name < st.ctx[size_t(b)].name; });
  for (size_t r = 0; r < idx.size(); r++) rank[size_t(idx[r])] = int(r);
  return rank;
}

void writeCalls(Stacks &st, const std::string &path) {
  std::vector<int> rank = ctxRanks(st);
  std::vector<size_t> idx(st.calls.size());
  for (size_t i = 0; i < idx.size(); i++) idx[i] = i;
  std::stable_sort(idx.begin(), idx.end(), [&](size_t a, size_t b) {
    const Call &x = st.calls[a], &y = st.calls[b];
    int rx = rank[size_t(x.ctx)], ry = rank[size_t(y.ctx)];
    if (rx != ry) return rx < ry;
    if (x.t0 != y.t0) return x.t0 < y.t0;
    return x.depth < y.depth;
  });
  Out o(path);
  csvRow(o, {"context", "function", "depth", "enter_cycle", "exit_cycle", "cycles", "closed"});
  std::vector<std::string> ctxField(st.ctx.size()), fnField(st.j.names.size() + 1);
  for (size_t i = 0; i < st.ctx.size(); i++) ctxField[i] = csvField(st.ctx[i].name);
  for (size_t i = 0; i <= st.j.names.size(); i++) fnField[i] = csvField(st.prog.name(int(i) - 1));
  std::string line;
  for (size_t i : idx) {
    const Call &c = st.calls[i];
    line.clear();
    line += ctxField[size_t(c.ctx)];
    line += ',';
    line += fnField[size_t(c.f + 1)];
    line += ',' + std::to_string(c.depth) + ',' + dec(c.t0) + ',' + dec(c.t1) + ',' + dec(c.t1 - c.t0) + ',' +
            (c.closed ? "1" : "0") + "\r\n";
    o.put(line);
  }
  o.close();
}

void writeFunctions(Stacks &st, const std::string &path) {
  // Rows keyed by (context, function index) or, with DWARF frames, (context, frame name id).
  struct Row { int ctx; int fi; int nameId; u128 incl = 0, excl = 0; u64 calls = 0; bool hasCalls = false; };
  std::vector<std::string> nameOf;                          // name id -> name (frames mode)
  std::unordered_map<std::string, int> nameIds;
  auto nameId = [&](const std::string &n) {
    auto it = nameIds.find(n);
    if (it != nameIds.end()) return it->second;
    int id = int(nameOf.size());
    nameOf.push_back(n);
    nameIds.emplace(n, id);
    return id;
  };
  std::vector<Row> rows;
  std::unordered_map<u64, size_t> index;
  auto rk = [](int ci, int id) { return (u64(uint32_t(ci)) << 32) | uint32_t(id + 1); };
  auto rowOf = [&](int ci, int fi, int nid) -> Row & {
    u64 k = rk(ci, st.frames ? nid : fi);
    auto it = index.find(k);
    if (it != index.end()) return rows[it->second];
    index.emplace(k, rows.size());
    rows.push_back({ci, fi, nid});
    return rows.back();
  };
  std::unordered_map<u64, u64> calls;
  std::vector<int> fnNameId;
  if (st.frames) {
    fnNameId.resize(st.j.names.size() + 1);
    for (size_t i = 0; i <= st.j.names.size(); i++) fnNameId[i] = nameId(st.prog.name(int(i) - 1));
  }
  for (const Call &c : st.calls) calls[rk(c.ctx, st.frames ? fnNameId[size_t(c.f + 1)] : c.f)]++;
  std::vector<std::pair<const std::string *, const std::string *>> lv;
  std::vector<std::string> own;
  std::vector<int> ids;
  for (size_t k = 0; k < st.keys.size(); k++) {
    u128 n = st.counts[k];
    int ci = std::get<0>(st.keys[k]);
    ids.clear();
    if (st.frames) {
      st.levelsOf(int(k), lv, own);
      for (auto &l : lv) ids.push_back(nameId(*l.second));
      rowOf(ci, -1, ids.back()).excl += n;
    } else {
      ids.push_back(std::get<2>(st.keys[k]));
      for (int nd = std::get<1>(st.keys[k]); nd != 0; nd = std::get<0>(st.nodes[size_t(nd)]))
        ids.push_back(std::get<1>(st.nodes[size_t(nd)]));
      rowOf(ci, ids[0], -1).excl += n;
    }
    std::sort(ids.begin(), ids.end());
    ids.erase(std::unique(ids.begin(), ids.end()), ids.end());
    for (int id : ids) {
      if (st.frames) rowOf(ci, -1, id).incl += n;
      else rowOf(ci, id, -1).incl += n;
    }
  }
  for (Row &r : rows) {
    auto it = calls.find(rk(r.ctx, st.frames ? r.nameId : r.fi));
    if (it != calls.end()) { r.calls = it->second; r.hasCalls = true; }
  }
  std::vector<int> rank = ctxRanks(st);
  auto nm = [&](const Row &r) -> const std::string & { return st.frames ? nameOf[size_t(r.nameId)] : st.prog.name(r.fi); };
  std::sort(rows.begin(), rows.end(), [&](const Row &a, const Row &b) {
    int ra = rank[size_t(a.ctx)], rb = rank[size_t(b.ctx)];
    if (ra != rb) return ra < rb;
    if (a.incl != b.incl) return a.incl > b.incl;
    const std::string &na = nm(a), &nb = nm(b);
    if (na != nb) return na < nb;
    return a.fi < b.fi;
  });
  Out o(path);
  csvRow(o, {"context", "function", "calls", "inclusive_cycles", "exclusive_cycles"});
  for (const Row &r : rows)
    csvRow(o, {st.ctx[size_t(r.ctx)].name, nm(r), r.hasCalls ? std::to_string(r.calls) : "", dec(r.incl),
               dec(r.excl)});
  o.close();
}

// ---- the trace -----------------------------------------------------------------------------------------------
struct Trace {
  std::string data;          // stdin
  const char *p = nullptr;
  size_t n = 0;
  void *map = nullptr;
};

void openTrace(const std::string &path, Trace &t) {
  if (path == "-") {
    char buf[1 << 16];
    ssize_t k;
    while ((k = read(0, buf, sizeof buf)) > 0) t.data.append(buf, size_t(k));
    if (k < 0) fail("cannot read " + path + ": " + strerror(errno));
    t.p = t.data.data();
    t.n = t.data.size();
    return;
  }
  int fd = open(path.c_str(), O_RDONLY);
  if (fd < 0) fail("cannot read " + path + ": " + strerror(errno));
  struct stat sb;
  if (fstat(fd, &sb)) fail("cannot read " + path + ": " + strerror(errno));
  if (S_ISDIR(sb.st_mode)) fail("cannot read " + path + ": " + strerror(EISDIR));
  if (S_ISREG(sb.st_mode)) {
    t.n = size_t(sb.st_size);
    if (t.n) {
      t.map = mmap(nullptr, t.n, PROT_READ, MAP_PRIVATE, fd, 0);
      if (t.map == MAP_FAILED) fail("cannot read " + path + ": " + strerror(errno));
      madvise(t.map, t.n, MADV_SEQUENTIAL);
      t.p = static_cast<const char *>(t.map);
    }
    close(fd);
    return;
  }
  char buf[1 << 16];
  ssize_t k;
  while ((k = read(fd, buf, sizeof buf)) > 0) t.data.append(buf, size_t(k));
  if (k < 0) fail("cannot read " + path + ": " + strerror(errno));
  close(fd);
  t.p = t.data.data();
  t.n = t.data.size();
}

std::string joinComma(const std::vector<std::string> &v) {
  std::string s;
  for (size_t i = 0; i < v.size(); i++) s += (i ? ", " : "") + v[i];
  return s;
}

void run(const Job &j) {
  Trace tr;
  openTrace(j.trace, tr);
  Csv csv(tr.p, tr.p + tr.n, j.trace);
  const std::string &path = j.trace;
  std::vector<std::string> cols;
  bool header = csv.row();
  if (header) cols = csv.fields;
  std::vector<std::string> need = j.ctxCols;
  need.push_back(j.cycleCol);
  need.push_back(j.pcCol);
  auto inCols = [&](const std::string &c) { return std::find(cols.begin(), cols.end(), c) != cols.end(); };
  bool hasFields = inCols("fields");
  std::vector<std::string> missing;
  for (auto &c : need)
    if (!inCols(c) && !hasFields) missing.push_back(c);
  std::sort(missing.begin(), missing.end());
  missing.erase(std::unique(missing.begin(), missing.end()), missing.end());
  if (!header || !missing.empty())
    fail(path + ": no column " + joinComma(missing.empty() ? need : missing) + " (columns: " + joinComma(cols) +
         "; name them with --context, --cycle, --pc)");
  // A column's value is at the last position of its name (csv.DictReader); a packed one is a field of `fields`.
  auto lastPos = [&](const std::string &c) {
    int k = -1;
    for (size_t i = 0; i < cols.size(); i++)
      if (cols[i] == c) k = int(i);
    return k;
  };
  struct ColSpec { std::string name; int pos; bool packed; };
  auto spec = [&](const std::string &c) { return ColSpec{c, lastPos(c), !inCols(c)}; };
  std::vector<ColSpec> ctxSpecs;
  for (auto &c : j.ctxCols) ctxSpecs.push_back(spec(c));
  ColSpec cycSpec = spec(j.cycleCol), pcSpec = spec(j.pcCol);
  int fieldsPos = lastPos("fields");

  bool keep = !j.outCalls.empty() || !j.outFunctions.empty();
  Stacks st(j, keep);
  std::string cname, cyc, pcs, tmp;
  std::vector<std::pair<std::string, std::string>> kv;
  u64 line = 1;
  bool kvRow = false;

  auto text = [&](int pos, const std::string &c, u64 ln) -> const std::string & {
    if (pos < 0 || size_t(pos) >= csv.fields.size())
      fail(path + ":" + dec(ln) + ": no value in column " + c + " (the row has fewer fields than the header)");
    const std::string &s = csv.fields[size_t(pos)];
    if (!isAscii(s) && !validUtf8(s)) fail(path + ":" + dec(ln) + ": column " + c + " is not UTF-8 text");
    return s;
  };
  auto num = [&](const std::string &what, const std::string &v, int base, u64 ln) -> u64 {
    u64 out = 0;
    NumRes r = pyInt(v, base, out);
    if (r == NUM_BAD) fail(path + ":" + dec(ln) + ": " + what + " '" + v + "' is not a number");
    if (r == NUM_RANGE) fail(path + ":" + dec(ln) + ": " + what + " '" + v + "' is outside 0..2^64-1");
    return out;
  };
  auto value = [&](const ColSpec &c, std::string &out, u64 ln) {
    if (!c.packed) {
      out = text(c.pos, c.name, ln);
      return;
    }
    const std::string &fields = text(fieldsPos, "fields", ln);
    if (!kvRow) {
      kv.clear();
      size_t b = 0;
      while (true) {
        size_t e = fields.find(';', b);
        std::string part = fields.substr(b, e == std::string::npos ? std::string::npos : e - b);
        size_t eq = part.find('=');
        if (eq != std::string::npos) {
          std::string k = part.substr(0, eq), v = part.substr(eq + 1);
          bool found = false;
          for (auto &x : kv)
            if (x.first == k) { x.second = v; found = true; }
          if (!found) kv.emplace_back(k, v);
        }
        if (e == std::string::npos) break;
        b = e + 1;
      }
      kvRow = true;
    }
    for (auto &x : kv)
      if (x.first == c.name) {
        out = dec(num("field " + c.name, x.second, 16, ln));
        return;
      }
    fail(path + ":" + dec(ln) + ": no column " + c.name + " and no field " + c.name + " in its fields (" + fields +
         "); name them with --context, --cycle, --pc");
  };

  while (csv.row()) {
    if (csv.fields.empty()) continue;                      // an empty line: no row
    line++;
    kvRow = false;
    value(cycSpec, cyc, line);
    if (!cyc.empty() && cyc[0] == '~')
      fail(path + ":" + dec(line) + ": cycle " + cyc +
           " is known only modulo the tick (a trace decoded --lossy); exact cycles need --profile-stall in the build");
    cname.clear();
    for (size_t i = 0; i < ctxSpecs.size(); i++) {
      value(ctxSpecs[i], tmp, line);
      if (i) cname += '/';
      cname += tmp;
    }
    u64 cycle = num("cycle", cyc, 0, line);
    value(pcSpec, pcs, line);
    u64 pc = num("pc", pcs, 0, line);
    st.record(cname, cycle, pc);
  }
  st.finish();
  u128 total = writeCollapsed(st, j.outCollapsed, j.outStacks);
  if (!j.outCalls.empty()) writeCalls(st, j.outCalls);
  if (!j.outFunctions.empty()) writeFunctions(st, j.outFunctions);
  Out s(j.outStats);
  s.put("records\t" + dec(st.records) + "\n");
  s.put("contexts\t" + dec(st.ctx.size()) + "\n");
  s.put("cycles\t" + dec(total) + "\n");
  s.put("no_dwarf\t" + dec(st.noDwarf) + "\n");
  for (auto &r : st.resyncs) s.put("resync\t" + dec(r.second) + "\t" + r.first + "\n");
  s.close();
}

} // namespace

int main(int argc, char **argv) {
  if (argc != 2) {
    fprintf(stderr, "usage: foldsim_profile_stacks_core JOBFILE (run by foldsim_profile_stacks.py --core compiled)\n");
    return 2;
  }
  std::string data = readFile(argv[1]);
  Job j = readJob(data);
  run(j);
  return 0;
}
