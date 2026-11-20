# vengine_price.py <the foldsim driver, beside the modules> <scratch dir>: a generation's fixed engines
# (foldsim_sim.json `vengines`, foldsim --vmem-sir-engine / --vmem-link-engine) in the kernel's price and SLLs:
# foldsim_degree.read_built (kind vengine at the measured engine cost), foldsim_sll_check.kernel_resources (their
# flops and URAM), vmem_controllers (each engine wired to its SLR group's classes, from the schedule's `slr groups:`
# section) and floorplan_vmem (vmem_ports.py --floorplan's vengine<k> pins).
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.realpath(sys.argv[1])))
import foldsim_degree as fd
import foldsim_sll_check as sc
d = sys.argv[2]
os.makedirs(d, exist_ok=True)
e = lambda g: dict(D=4096, L=1024, FENCE=3056, BW=26, ROWS=16, GROUP=g, ABW=6, SLR=g, BASE=0)
json.dump(dict(vports=[dict(DW=512, OW=20, MW=64, TW=4, LMAX=8, COPY=0, ZERO=0, HZ=8, NEED_IN=0, BYTES=4096)],
               vengines=[e(0), e(1), e(1)], vmem=[]), open(f'{d}/foldsim_sim.json', 'w'))
open(f'{d}/foldsim_sim.vh', 'w').write('`define FOLDSIM_VMEM_VPORT\n')
b = fd.read_built(f'{d}/foldsim_sim.json')
print('built:', sorted(b['counts'].items()), 'uram', b.get('uram'), 'ff', b.get('ff'))
print('engine:', [(c['kind'], c['logic'], c['lutram'], c['bram'], c['uram']) for c in b['controllers'] if c['kind'] == 'vengine'][0])
region = dict(kernel=dict(ctl_lut_scale=dict(vmem=1.0, engine=1.0), ctl_bram_scale=1.0, base_lut=1000, mem_port_lut=0,
                          mem_fold_lut=0, ff=500.0))
k = sc.kernel_resources(d, region)
print('kernel:', {x: round(k[x]) for x in ('lut', 'lutram', 'ff', 'bram', 'uram')})
stext = '  slr groups:\n    slr0 (100 sites): A B\n    slr1 (90 sites): C\n'
for c in sc.vmem_controllers(d, stext):
    print('ctl', c['name'], c['cls'], sorted(c['members']), c['port_bits'])
fp = f'{d}/fp.tcl'
open(fp, 'w').write(sc.VMEM_FLOORPLAN_MARK + '\n' + ''.join(
    f'set c [get_cells -quiet -hierarchical -regexp {{.*/vengine{k}$}}]\n'
    f'if {{[llength $c] == 1}} {{ set_property USER_SLR_ASSIGNMENT SLR{s} $c }}\n' for k, s in ((0, 2), (1, 1), (2, 1))))
print('pins:', sorted(sc.floorplan_vmem(fp)['ctrls'].items()))
