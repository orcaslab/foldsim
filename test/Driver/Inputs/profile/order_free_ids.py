"""The profile check's order-free comparison (foldsim.order_free): what defines an operand is told apart by
its identity, never by its type alone. Registers whose name the printer gives as their SSA name (the name
attribute elided), two memories' read ports, and an instance's results are each told apart; a loop that only
an instance cuts compares as any other circuit; a loop no state or instance cuts (combinational) leaves the
module undetermined by its digests, so profile_same checks it by what it computes (never taken as the same
unchecked)."""
import importlib.machinery, importlib.util, os, sys, tempfile
tools = sys.argv[1]
loader = importlib.machinery.SourceFileLoader('foldsim_driver', tools + '/foldsim')
spec = importlib.util.spec_from_loader('foldsim_driver', loader)
fs = importlib.util.module_from_spec(spec)
sys.argv = ['foldsim']
loader.exec_module(fs)


def mod(body, ports='in %clk : !seq.clock, in %a : i8, out y : i8'):
    return 'module {\n  hw.module @M(' + ports + ') {\n' + body + '  }\n}\n'


# Two registers of one type, their names elided by the printer; the output reads the one or the other.
REGS = '''    %p = seq.firreg %a clock %clk : i8
    %q = seq.firreg %0 clock %clk : i8
    %0 = comb.xor %a, %p : i8
    %c1_i8 = hw.constant 1 : i8
    %1 = comb.add %{}, %c1_i8 : i8
    hw.output %1 : i8
'''
# Two memories of one type; the output reads the one or the other's read port.
MEMS = '''    %m1 = seq.firmem 1, 1, undefined, undefined : <16 x 8>
    %m2 = seq.firmem 1, 1, undefined, undefined : <16 x 8>
    %ad = comb.extract %a from 0 : (i8) -> i4
    %r1 = seq.firmem.read_port %m1[%ad], clock %clk : <16 x 8>
    %r2 = seq.firmem.read_port %m2[%ad], clock %clk : <16 x 8>
    seq.firmem.write_port %m1[%ad] = %a, clock %clk enable %e : <16 x 8>
    seq.firmem.write_port %m2[%ad] = %r1, clock %clk enable %e : <16 x 8>
    %e = comb.extract %a from 7 : (i8) -> i1
    %1 = comb.add %{}, %a : i8
    hw.output %1 : i8
'''
# A loop through an instance: its output, through logic, its input.
INST = '''  hw.module @N(in %clk : !seq.clock, in %d : i8, out q : i8) {
    %r = seq.firreg %d clock %clk : i8
    hw.output %r : i8
  }
'''
LOOPI = '''    %0 = comb.xor %a, %i.q : i8
    %i.q = hw.instance "i" @N(clk: %clk: !seq.clock, d: %0: i8) -> (q: i8)
    hw.output %i.q : i8
'''
LOOPI2 = '''    %i.q = hw.instance "i" @N(clk: %clk: !seq.clock, d: %0: i8) -> (q: i8)
    %0 = comb.xor %a, %i.q : i8
    hw.output %i.q : i8
'''
# A value read twice in one cone (%0 by %1 and by %2): shared, no loop. In this order the digest of %2 meets
# %0 again while it is still pending beside %1 -- no loop either (the check flagged it as one, and every such
# module of a large design went to foldsim-equiv).
SHARED = '''    %r = seq.firreg %2 clock %clk {name = "r"} : i8
    %0 = comb.xor %a, %r : i8
    %1 = comb.and %0, %a : i8
    %2 = comb.add %0, %1 : i8
    hw.output %2 : i8
'''
SHARED2 = '''    %2 = comb.add %0, %1 : i8
    %1 = comb.and %0, %a : i8
    %0 = comb.xor %a, %r : i8
    %r = seq.firreg %2 clock %clk {name = "r"} : i8
    hw.output %2 : i8
'''
# Two registers of one name (an array's elements, split, keep its name; the printer elides the attribute of the
# one it names %r): told apart by what they take next, so reading the one or the other differs, in either order.
# Two of one name that take the same next are not told apart: the module is flagged, checked by what it computes.
SAME = '''    %r = seq.firreg %a clock %clk : i8
    %r_0 = seq.firreg %0 clock %clk {{name = "r"}} : i8
    %0 = comb.xor %a, %r : i8
    hw.output %{} : i8
'''
SAME2 = '''    %0 = comb.xor %a, %r_0 : i8
    %r_0 = seq.firreg %a clock %clk {{name = "r"}} : i8
    %r = seq.firreg %0 clock %clk : i8
    hw.output %{} : i8
'''
ALIKE = '''    %r = seq.firreg %a clock %clk : i8
    %r_0 = seq.firreg %a clock %clk {{name = "r"}} : i8
    %0 = comb.xor %r, %r_0 : i8
    %1 = comb.add %{}, %0 : i8
    hw.output %1 : i8
'''
# A loop through a memory's read port: one that reads a cycle late (read latency 1) cuts it as a register does;
# one that reads at once (read latency 0) does not. Two read ports of one memory at one address are one value.
LATE = '''    %m = seq.firmem {}, 1, undefined, undefined : <16 x 8>
    %ad = comb.extract %d from 0 : (i8) -> i4
    %d = seq.firmem.read_port %m[%ad], clock %clk : <16 x 8>
    %e = seq.firmem.read_port %m[%ad], clock %clk : <16 x 8>
    %one = hw.constant true
    seq.firmem.write_port %m[%ad] = %a, clock %clk enable %one : <16 x 8>
    %1 = comb.add %{}, %a : i8
    hw.output %1 : i8
'''
# A combinational loop (no state cuts it).
COMB = '''    %0 = comb.xor %a, %1 : i8
    %1 = comb.and %0, %a : i8
    hw.output %1 : i8
'''

f = fs.order_free
print('registers by name:', 'told apart' if f(mod(REGS.format('p'))) != f(mod(REGS.format('q'))) else 'WRONG: one')
print('read ports:', 'told apart' if f(mod(MEMS.format('r1'))) != f(mod(MEMS.format('r2'))) else 'WRONG: one')
withN = lambda b: 'module {\n' + INST + '  hw.module @M(in %clk : !seq.clock, in %a : i8, out y : i8) {\n' + b + '  }\n}\n'
a, b = f(withN(LOOPI)), f(withN(LOOPI2))
print('instance loop:', 'the same, no loop left' if a == b and not a['M'][2] else 'WRONG', a['M'][2])
a, b = f(mod(SHARED)), f(mod(SHARED2))
print('shared operand:', 'no loop, the same in either order' if a == b and not a['M'][2] else 'WRONG', a['M'][2])
c = f(mod(SHARED2.replace('comb.and %0, %a', 'comb.and %a, %0')))
print('shared operand, an operand swapped:', 'differs' if c != a else 'WRONG: the same')
one, other = f(mod(SAME.format('r'))), f(mod(SAME.format('r_0')))
print('registers of one name:', 'told apart' if one != other and not one['M'][2] else 'WRONG',
      'the same in another order' if one == f(mod(SAME2.format('r_0'))) and other == f(mod(SAME2.format('r')))
      else 'WRONG: not the same')
print('registers of one name, alike:', 'flagged' if f(mod(ALIKE.format('r')))['M'][2] else 'WRONG: not flagged')
print('read port, read late:', 'no loop' if not f(mod(LATE.format(1, 'd')))['M'][2] else 'WRONG: a loop',
      'one value' if f(mod(LATE.format(1, 'd'))) == f(mod(LATE.format(1, 'e'))) else 'WRONG: two')
print('read port, read at once:', 'flagged' if f(mod(LATE.format(0, 'd')))['M'][2] else 'WRONG: not flagged')
print('combinational loop:', 'flagged' if f(mod(COMB))['M'][2] else 'WRONG: not flagged')
work = tempfile.mkdtemp()
pf, qf = os.path.join(work, 'p.mlir'), os.path.join(work, 'q.mlir')
open(pf, 'w').write(mod(COMB))
open(qf, 'w').write(mod(COMB))
why, how = fs.profile_same(os.path.join(tools, 'foldsim-opt'), mod(COMB), mod(COMB), pf, qf, os.path.join(work, 'w'))
print('combinational loop, the same text:', 'WRONG: taken as the same unchecked' if how and 'another order' in how
      else ('refused: ' + why[:40]) if why else 'checked by what it computes')
