"""The profile check's order-free comparison (foldsim.order_free): a model's operations in another order
compare equal; an operand swapped, a constant changed, a register renamed or an operation more do not."""
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader('foldsim_driver', sys.argv[1] + '/foldsim')
spec = importlib.util.spec_from_loader('foldsim_driver', loader)
fs = importlib.util.module_from_spec(spec)
sys.argv = ['foldsim']
loader.exec_module(fs)
A = '''module {
  hw.module @M(in %clk : !seq.clock, in %a : i4, in %b : i4, out y : i4) {
    %c1_i4 = hw.constant 1 : i4
    %0 = comb.sub %a, %r : i4
    %1 = comb.add %0, %c1_i4 : i4
    %r = seq.firreg %1 clock %clk {name = "r"} : i4
    %2 = comb.xor %r, %b : i4
    %s = seq.firreg %2 clock %clk {name = "s"} : i4
    hw.output %s : i4
  }
}
'''
# The same circuit, its operations in another order and numbered otherwise.
B = '''module {
  hw.module @M(in %clk : !seq.clock, in %a : i4, in %b : i4, out y : i4) {
    %s = seq.firreg %7 clock %clk {name = "s"} : i4
    %7 = comb.xor %r, %b : i4
    %r = seq.firreg %9 clock %clk {name = "r"} : i4
    %c1_i4 = hw.constant 1 : i4
    %9 = comb.add %8, %c1_i4 : i4
    %8 = comb.sub %a, %r : i4
    hw.output %s : i4
  }
}
'''
cases = {'reordered': (B, True), 'swapped': (B.replace('comb.sub %a, %r', 'comb.sub %r, %a'), False),
         'constant': (B.replace('constant 1 : i4', 'constant 2 : i4'), False),
         'renamed': (B.replace('{name = "r"}', '{name = "q"}'), False),
         'more': (B.replace('    hw.output', '    %x = seq.firreg %a clock %clk {name = "x"} : i4\n    hw.output'), False)}
for name, (text, same) in cases.items():
    got = fs.order_free(A) == fs.order_free(text)
    print(f'{name}: {"same" if got else "differs"} ({"ok" if got == same else "WRONG"})')
