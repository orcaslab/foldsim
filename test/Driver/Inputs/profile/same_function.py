"""The profile check's last comparison (foldsim.profile_same): a module the order-free comparison finds not
the same may be one function in another form, which the canonicalizer leaves as it is (an xor against an or
of two ands): shown the same by what it computes. A module that computes otherwise is refused, by name."""
import importlib.machinery, importlib.util, os, sys, tempfile
tools = sys.argv[1]
loader = importlib.machinery.SourceFileLoader('foldsim_driver', tools + '/foldsim')
spec = importlib.util.spec_from_loader('foldsim_driver', loader)
fs = importlib.util.module_from_spec(spec)
sys.argv = ['foldsim']
loader.exec_module(fs)
A = '''module {
  hw.module @N(in %clk : !seq.clock, in %a : i1, out y : i1) {
    %n = seq.firreg %a clock %clk {name = "n"} : i1
    hw.output %n : i1
  }
  hw.module @M(in %clk : !seq.clock, in %a : i1, in %b : i1, out y : i1, out z : i1) {
    %0 = comb.xor %a, %r : i1
    %r = seq.firreg %0 clock %clk {name = "r"} : i1
    %1 = comb.and %r, %b : i1
    %i.y = hw.instance "i" @N(clk: %clk : !seq.clock, a: %1 : i1) -> (y: i1)
    hw.output %r, %i.y : i1, i1
  }
}
'''
FORM = '''    %true = hw.constant true
    %na = comb.xor %a, %true : i1
    %nr = comb.xor %r, %true : i1
    %p = comb.and %a, %nr : i1
    %q = comb.and %na, %r : i1
    %0 = comb.or %p, %q : i1'''
# The same function in another form: a xor r as (a & ~r) | (~a & r).
B = A.replace('    %0 = comb.xor %a, %r : i1', FORM)
cases = {'reordered': (A.replace('''    %0 = comb.xor %a, %r : i1
    %r = seq.firreg''', '''    %r = seq.firreg''').replace('    %1 = comb.and', '    %0 = comb.xor %a, %r : i1\n    %1 = comb.and'),
                       True),
         'other form': (B, True),
         'other function': (B.replace('%0 = comb.or %p, %q', '%0 = comb.and %p, %q'), False),
         'other port': (A.replace('in %b : i1, out y', 'in %c : i1, out y').replace('%r, %b', '%r, %c'), False)}
work = tempfile.mkdtemp()
for name, (text, same) in cases.items():
    files = []
    for side, t in (('profile', A), ('plain', text)):
        files.append(os.path.join(work, f'{side}.mlir'))
        open(files[-1], 'w').write(t)
    why, how = fs.profile_same(tools + '/foldsim-opt', A, text, *files, os.path.join(work, 'equiv'))
    print(f'{name}: {"same" + (how or "") if why is None else "refused: " + why[:60]} '
          f'({"ok" if (why is None) == same else "WRONG"})')
# Reconvergent logic (%0 read by %1 and %2, %2 by the register and the output): in another order, the same
# operations -- shown so without a solver (no loop: a value read twice is shared). An operand of a
# subtraction swapped is another function: refused.
S = '''module {
  hw.module @M(in %clk : !seq.clock, in %a : i4, out y : i4) {
    %r = seq.firreg %2 clock %clk {name = "r"} : i4
    %0 = comb.xor %a, %r : i4
    %1 = comb.sub %0, %a : i4
    %2 = comb.add %0, %1 : i4
    hw.output %2 : i4
  }
}
'''
S2 = S.replace('''    %r = seq.firreg %2 clock %clk {name = "r"} : i4
    %0 = comb.xor %a, %r : i4
    %1 = comb.sub %0, %a : i4
    %2 = comb.add %0, %1 : i4''', '''    %2 = comb.add %0, %1 : i4
    %1 = comb.sub %0, %a : i4
    %0 = comb.xor %a, %r : i4
    %r = seq.firreg %2 clock %clk {name = "r"} : i4''')
for name, (text, same) in {'reconvergent, reordered': (S2, True),
                           'reconvergent, an operand swapped': (S2.replace('comb.sub %0, %a', 'comb.sub %a, %0'), False)}.items():
    files = []
    for side, t in (('profile', S), ('plain', text)):
        files.append(os.path.join(work, f'{side}.mlir'))
        open(files[-1], 'w').write(t)
    why, how = fs.profile_same(tools + '/foldsim-opt', S, text, *files, os.path.join(work, 'equiv'))
    print(f'{name}: {"same" + (how or "") if why is None else "refused: " + why[:60]} '
          f'({"ok" if (why is None) == same else "WRONG"})')
