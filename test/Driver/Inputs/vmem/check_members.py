"""check_members.py <members json> <foldsim_sim.mlir>: every class virtual memory's member record (vmem-members-out)
against the copy module it describes: the input at first_input is its rsp_valid, the outputs from first_output are its
rd_valid, rd_inst, rd_row (row_bits wide) and, six on, wr_data (data_bits wide). Prints OK or the first mismatch."""
import json
import re
import sys

j = json.load(open(sys.argv[1]))
text = open(sys.argv[2]).read()
bad = []
n = 0
for m in j['members']:
    if m['kind'] not in ('target_memory', 'state_row'):
        continue
    hdr = None
    for mod in (m['class'] + '_static', m['model'] + '_static'):
        h = re.search(r'hw\.module (?:private )?@' + re.escape(mod) + r'\((.*?)\) \{', text)
        if h:
            hdr = h.group(1)
            break
    if hdr is None:
        bad.append(f"{m['class']}:{m['name']}: no copy module")
        continue
    ins = re.findall(r'in %(\S+) : (\S+?)(?:,|$)', hdr)
    outs = re.findall(r'out (\S+) : (\S+?)(?:,|$)', hdr)
    fi, fo = m['copy_out']['first_input'], m['copy_out']['first_output']
    want = [(ins, fi, '_rsp_valid', 'i1'), (outs, fo, '_rd_valid', 'i1'), (outs, fo + 1, '_rd_inst', None),
            (outs, fo + 2, '_rd_row', f"i{m['row_bits']}"), (outs, fo + 6, '_wr_data', f"i{m['data_bits']}")]
    for ports, i, suffix, ty in want:
        if i >= len(ports) or not ports[i][0].endswith(suffix) or (ty and ports[i][1] != ty):
            got = ports[i] if i < len(ports) else None
            bad.append(f"{m['class']}:{m['name']}: port {i} is {got}, want *{suffix} {ty or ''}")
            break
    n += 1
print(f"members checked {n}: " + ('OK' if not bad else 'BAD ' + bad[0]))
sys.exit(1 if bad else 0)
