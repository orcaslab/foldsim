"""--state-tie (foldsim_storage.pick_round): argv[1] is the foldsim driver,
beside the modules. Two polished rounds of the 16-SM A100-32 recipe, far
apart and 1.1e-5 apart in peak use, as the inputs moved them a32-X16 11-20."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(sys.argv[1])))
import foldsim_storage as s  # noqa: E402

limit = dict(lut=1.0, bram=1.0, uram=1.0, hbm=1.0)
pools, offchip = ['lut', 'bram', 'uram', 'hbm'], ['hbm']


def rnd(name, lut, bram, uram):
    used = dict(lut=lut, bram=bram, uram=uram, hbm=0.0)
    return ((False, False, max(lut, bram, uram)), name, used)


for when, r0 in (('before', rnd('r0', 0.980445, 0.70, 0.40)), ('after', rnd('r0', 0.980371, 0.70, 0.40))):
    r2 = rnd('r2', 0.92, 0.980382, 0.80)
    rounds = [r0, r2]
    best = min(rounds, key=lambda r: r[0])
    for tie in (0.0, 0.005):
        print(f'{when} tie {tie}: {s.pick_round(rounds, best, limit, pools, offchip, tie)[1]}')
# A round that does not place is never a tie.
bad = ((True, False, 0.5), 'over', dict(lut=0.5, bram=0.1, uram=0.1, hbm=0.0))
ok = rnd('ok', 0.99, 0.99, 0.99)
print('placing:', s.pick_round([bad, ok], ok, limit, pools, offchip, 0.5)[1])
print('default tie', s.POLISH_TIE)
