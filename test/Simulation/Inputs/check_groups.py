#!/usr/bin/env python3
"""check_groups.py PLAIN.csv GROUPS.csv GROUP: decode --groups (C4) against decode without it. GROUPS.csv must be
PLAIN.csv's lines plus, for every sample and instance that has fields GROUP_<k>, one line labelled GROUP whose value
is their sum. Prints `groups: N lines of GROUP, each the sum of its K fields` or the first difference."""
import collections
import csv
import sys

plain, grouped, name = sys.argv[1], sys.argv[2], sys.argv[3]
p = list(csv.reader(open(plain)))
g = list(csv.reader(open(grouped)))
extra = [r for r in g if r[6] == name]
rest = [r for r in g if r[6] != name]
if rest != p:
    sys.exit('groups: the other lines differ from decode without --groups')
sums, parts = collections.defaultdict(int), collections.defaultdict(int)
for r in p:
    if r[6].startswith(name + '_'):
        k = tuple(r[:6])
        sums[k] += int(r[8])
        parts[k] += 1
if not extra or len(extra) != len(sums):
    sys.exit(f'groups: {len(extra)} lines of {name}, {len(sums)} samples with its fields')
for r in extra:
    if int(r[8]) != sums.get(tuple(r[:6])) or r[7] != 'acc':
        sys.exit(f'groups: {",".join(r)}: not the sum {sums.get(tuple(r[:6]))}')
print(f'groups: {len(extra)} lines of {name}, each the sum of its {max(parts.values())} fields')
