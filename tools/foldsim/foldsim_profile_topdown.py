#!/usr/bin/env python3
"""foldsim_profile_topdown.py: a cycle-accounting view with categories the user defines (FOLDSIM_PROFILE, C8).

Input: profile.csv (docs/profiling.md, "The CSV") and a TOML file of categories. Each category is a sum of
counting events (acc labels, histogram bins as label[k]) of one instance; categories may name a group for display.
Nothing is keyed to a design: the user says which events make which category.

    total = "cycles"            # the whole: the interval's target cycles (default), or a counting event label
    [[category]]
    name = "issued"
    events = ["issue"]
    [[category]]
    name = "memory"
    group = "stalled"
    events = ["stall_lsu", "stall_dcache"]

For every instance (RTL path) that has every event of at least one category, over target cycles [--from, --to)
(default: 0 to the last sample), each category's count and its share of the total, plus "unattributed" (the
total minus the categories). A category whose events an instance lacks is left out for that instance. Categories
that add up to more than the total overlap: refused by name, with the instance and the sums. An instance whose
values are "absent" in the CSV is reported absent.

Outputs: --csv FILE (config, rtl_path, group, category, count, total, share), --svg FILE (a stacked bar per
instance), and with --by-class the same summed over the instances of each class (rtl_path "<class>[*]").
"""

import argparse
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import foldsim_profile_table as pt  # noqa: E402
from foldsim_manifest import toml_module  # noqa: E402

UNATTRIBUTED = "unattributed"


def read_categories(path):
    toml = toml_module()
    if toml is None:
        raise pt.ProfileError(f"{path}: a TOML categories file needs Python >= 3.11 or the tomli package "
                              f"(apt install python3-tomli, or pip install tomli); this is Python "
                              f"{sys.version.split()[0]}")
    with open(path, "rb") as f:
        cfg = toml.load(f)
    cats = cfg.get("category", [])
    if not cats:
        raise pt.ProfileError(f"{path}: no [[category]] entries")
    seen = set()
    for c in cats:
        if "name" not in c or not c.get("events"):
            raise pt.ProfileError(f"{path}: every category needs a name and a non-empty events list ({c})")
        if c["name"] in seen or c["name"] == UNATTRIBUTED:
            raise pt.ProfileError(f"{path}: category name '{c['name']}' used twice or reserved")
        seen.add(c["name"])
    return cfg.get("total", "cycles"), cats


def counts(samples, t_from, t_to, needed):
    """(config, rtl) -> {event column: count over [t_from, t_to)} for the counting events in `needed`, None where
    absent. Events no category uses are not read, so they need no sample at the interval's ends."""
    at = defaultdict(dict)
    meta = {}
    for s in samples:
        col = pt.column(s.label, s.kind)
        if pt.counting(s.kind) and col in needed:
            at[(s.config, s.rtl, col)][s.cycle] = s.value
            meta[(s.config, s.rtl)] = s.cls
    out = defaultdict(dict)
    for (cfg, rtl, col), byc in at.items():
        if t_to not in byc or (t_from != 0 and t_from not in byc):
            raise pt.ProfileError(f"{rtl}:{col} (config {cfg}) has no sample at target cycle "
                                  f"{t_to if t_to not in byc else t_from}")
        hi, lo = byc[t_to], (0 if t_from == 0 else byc[t_from])
        out[(cfg, rtl)][col] = None if hi is None or lo is None else hi - lo
    return out, meta


def account(table, meta, total_spec, cats, t_from, t_to):
    rows = []
    for (cfg, rtl) in sorted(table, key=lambda k: (k[0], pt.natural(k[1]))):
        ev = table[(cfg, rtl)]
        mine = [c for c in cats if all(e in ev for e in c["events"])]
        if not mine:
            continue
        if any(ev[e] is None for c in mine for e in c["events"]):
            rows.append((cfg, rtl, meta[(cfg, rtl)], "", pt.ABSENT, None, None))
            continue
        if total_spec == "cycles":
            total = t_to - t_from
        elif total_spec in ev:
            total = ev[total_spec]
        else:
            raise pt.ProfileError(f"{rtl} (config {cfg}): the total event '{total_spec}' is not sampled there")
        used = 0
        for c in mine:
            n = sum(ev[e] for e in c["events"])
            used += n
            rows.append((cfg, rtl, meta[(cfg, rtl)], c.get("group", ""), c["name"], n, total))
        if used > total:
            raise pt.ProfileError(f"{rtl} (config {cfg}): categories {', '.join(c['name'] for c in mine)} add up "
                                  f"to {used}, more than the total {total}: they overlap")
        rows.append((cfg, rtl, meta[(cfg, rtl)], "", UNATTRIBUTED, total - used, total))
    return rows


def by_class(rows):
    agg, tot, order = defaultdict(int), defaultdict(int), []
    absent = set()
    for cfg, rtl, cls, grp, cat, n, total in rows:
        key = (cfg, f"{cls}[*]", cls, grp, cat)
        if n is None:
            absent.add((cfg, rtl))
            continue
        if key not in agg:
            order.append(key)
        agg[key] += n
        if cat == UNATTRIBUTED:
            tot[(cfg, cls)] += total
    return [(cfg, name, cls, grp, cat, agg[(cfg, name, cls, grp, cat)], tot[(cfg, cls)])
            for (cfg, name, cls, grp, cat) in order]


def write_csv(path, rows):
    import csv
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["config", "rtl_path", "group", "category", "count", "total", "share"])
        for cfg, rtl, cls, grp, cat, n, total in rows:
            if n is None:
                w.writerow([cfg, rtl, "", pt.ABSENT, pt.ABSENT, pt.ABSENT, pt.ABSENT])
            else:
                w.writerow([cfg, rtl, grp, cat, n, total, f"{n / total:.6g}" if total else ""])


PALETTE = ["#2774AE", "#FFC72B", "#8AB8E8", "#00375B", "#E07B39", "#6BA539", "#A05EB5", "#C94F4F", "#4FB3BF"]


def write_svg(path, rows, cats, title):
    names = [c["name"] for c in cats] + [UNATTRIBUTED]
    col = {n: PALETTE[i % len(PALETTE)] for i, n in enumerate(names[:-1])}
    col[UNATTRIBUTED] = "#DDDDDD"
    bars = defaultdict(list)
    order = []
    for cfg, rtl, cls, grp, cat, n, total in rows:
        key = (cfg, rtl)
        if key not in bars:
            order.append(key)
        bars[key].append((cat, n, total))
    left, barw, rowh, top = 280, 600, 18, 60
    height = top + rowh * len(order) + 40 + 18 * ((len(names) + 3) // 4)
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{left + barw + 40}" height="{height}" '
           f'font-family="Verdana" font-size="10"><rect width="100%" height="100%" fill="white"/>',
           f'<text x="{left}" y="20" font-size="13">{pt_esc(title)}</text>']
    multi = len({k[0] for k in order}) > 1
    for i, key in enumerate(order):
        cfg, rtl = key
        y = top + i * rowh
        label = f"{cfg} {rtl}" if multi else rtl
        out.append(f'<text x="{left - 6}" y="{y + rowh - 5}" text-anchor="end">{pt_esc(label)}</text>')
        x = left
        for cat, n, total in bars[key]:
            if n is None:
                out.append(f'<text x="{left}" y="{y + rowh - 5}" fill="#888">absent</text>')
                break
            w = barw * n / total if total else 0
            out.append(f'<g><title>{pt_esc(rtl)}: {pt_esc(cat)} {n} of {total} ({100.0 * n / total:.1f}%)</title>'
                       f'<rect x="{x:.2f}" y="{y}" width="{w:.2f}" height="{rowh - 3}" fill="{col[cat]}"/></g>')
            x += w
    ly = top + rowh * len(order) + 20
    for j, n in enumerate(names):
        x, y = left + (j % 4) * 150, ly + (j // 4) * 18
        out.append(f'<rect x="{x}" y="{y - 9}" width="10" height="10" fill="{col[n]}"/>'
                   f'<text x="{x + 14}" y="{y}">{pt_esc(n)}</text>')
    out.append("</svg>")
    with open(path, "w") as f:
        f.write("\n".join(out) + "\n")


def pt_esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("profile")
    ap.add_argument("--categories", required=True, help="TOML file of categories")
    ap.add_argument("--from", dest="t_from", type=int, default=0)
    ap.add_argument("--to", dest="t_to", help="a sampled target cycle (default: the last sample)")
    ap.add_argument("--by-class", action="store_true")
    ap.add_argument("--csv")
    ap.add_argument("--svg")
    ap.add_argument("--title", default="cycle accounting")
    a = ap.parse_args(argv)
    try:
        total_spec, cats = read_categories(a.categories)
        samples = pt.load(a.profile)
        if not samples:
            raise pt.ProfileError("no samples")
        t_to = int(a.t_to) if a.t_to else max(s.cycle for s in samples)
        if t_to <= a.t_from:
            raise pt.ProfileError(f"--to {t_to} is not after --from {a.t_from}")
        needed = {e for c in cats for e in c["events"]} | {total_spec}
        table, meta = counts(samples, a.t_from, t_to, needed)
        rows = account(table, meta, total_spec, cats, a.t_from, t_to)
        if not rows:
            raise pt.ProfileError("no instance has every event of any category")
        if a.by_class:
            rows = by_class(rows)
        if a.csv:
            write_csv(a.csv, rows)
        if a.svg:
            write_svg(a.svg, rows, cats, f"{a.title}: target cycles [{a.t_from}, {t_to})")
    except (pt.ProfileError, OSError, ValueError) as ex:  # a TOMLDecodeError is a ValueError
        sys.exit(f"foldsim_profile_topdown: {ex}")
    n = len({(r[0], r[1]) for r in rows})
    print(f"foldsim_profile_topdown: {n} rows, {len(cats)} categories, target cycles [{a.t_from}, {t_to})",
          file=sys.stderr)


if __name__ == "__main__":
    main()
