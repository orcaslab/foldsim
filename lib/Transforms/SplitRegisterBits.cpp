//===- SplitRegisterBits.cpp - One register per bit, for provenance -------===//
//
// `foldsim-split-register-bits` (state snapshot, C10; an analysis, never part
// of a simulator): every register of an integer of more than one bit becomes
// one register per bit, named `<name>@<bit>`, with the same clock, reset and
// that bit of its reset value and next value. The driver runs its own passes
// on the result: the bits of a design's register that are left in the models
// are then known by name (a register the passes narrow keeps its name but not
// which bits it holds). `report`: per register its bits and the bits whose
// reset value is a constant (JSON), for the bits that are removed.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "foldsim/Observers.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/Pass/Pass.h"
#include "llvm/Support/FormatVariadic.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/raw_ostream.h"

namespace foldsim {
#define GEN_PASS_DEF_SPLITREGISTERBITS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {
struct SplitRegisterBitsPass
    : public foldsim::impl::SplitRegisterBitsBase<SplitRegisterBitsPass> {
  using SplitRegisterBitsBase::SplitRegisterBitsBase;
  void runOnOperation() override {
    llvm::json::Object all;
    for (auto module : getOperation().getOps<hw::HWModuleOp>()) {
      llvm::json::Object regsOf;
      SmallVector<seq::FirRegOp> regs;
      for (auto reg : module.getBodyBlock()->getOps<seq::FirRegOp>())
        regs.push_back(reg);
      for (auto reg : regs) {
        auto width = hw::getBitWidth(reg.getType());
        if (width < 1)
          continue;
        // The reset value's constant bits (a string of 0, 1 and x, bit 0 last).
        std::string resets(width, 'x');
        if (reg.getReset())
          if (auto c = reg.getResetValue().getDefiningOp<hw::ConstantOp>())
            for (unsigned i = 0; i < width; ++i)
              resets[width - 1 - i] = c.getValue()[i] ? '1' : '0';
        regsOf[reg.getName()] = llvm::json::Object{{"bits", int64_t(width)}, {"reset", resets}};
        // (An observer, or a watched register, stays whole: the passes that
        // keep observers know them by their names, and their bits are all
        // the simulator's.)
        if (width < 2 || reg.getInnerSymAttr() || reg.getPresetAttr())
          continue;
#ifdef FOLDSIM_PROFILE
        if (foldsim::observerOf(reg) || foldsim::watchedOf(reg))
          continue;
#endif
        // (An observer -- FOLDSIM_PROFILE -- keeps its name, which the
        // observers' passes check: left whole, it is no state of the target.)
        if (StringRef(reg.getName()).contains(foldsim::kObserverPrefix))
          continue;
        ImplicitLocOpBuilder b(reg.getLoc(), reg);
        auto intType = b.getIntegerType(width);
        auto asInt = [&](Value v) -> Value {
          return v.getType() == intType ? v : Value(hw::BitcastOp::create(b, intType, v));
        };
        Value next = asInt(reg.getNext());
        Value resetValue = reg.getReset() ? asInt(reg.getResetValue()) : Value();
        SmallVector<Value> bits;
        for (int i = int(width) - 1; i >= 0; --i) {
          auto name = b.getStringAttr(reg.getName() + "@" + Twine(i));
          Value n = comb::ExtractOp::create(b, b.getI1Type(), next, i);
          Value bit = reg.getReset()
                          ? seq::FirRegOp::create(
                                b, n, reg.getClk(), name, reg.getReset(),
                                comb::ExtractOp::create(b, b.getI1Type(), resetValue, i),
                                hw::InnerSymAttr{}, reg.getIsAsync())
                          : seq::FirRegOp::create(b, n, reg.getClk(), name);
          bits.push_back(bit);
        }
        Value whole = comb::ConcatOp::create(b, bits);
        if (reg.getType() != intType)
          whole = hw::BitcastOp::create(b, reg.getType(), whole);
        reg.getResult().replaceAllUsesWith(whole);
        // (The bits' next values read the old register through its users'
        // operands, now the concatenation: nothing reads the old one.)
        reg.erase();
      }
      all[module.getName()] = std::move(regsOf);
    }
    if (report.empty())
      return;
    std::error_code ec;
    llvm::raw_fd_ostream os(report, ec);
    if (ec) {
      getOperation().emitError("foldsim-split-register-bits: cannot write '") << report << "'";
      return signalPassFailure();
    }
    os << llvm::formatv("{0}", llvm::json::Value(std::move(all))) << "\n";
  }
};
} // namespace
