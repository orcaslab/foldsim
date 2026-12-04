#!/usr/bin/env python3
"""foldsim_profile_heatmap.py: per-instance heatmaps of counter samples, as self-contained SVG (FOLDSIM_PROFILE, C8).

Input: profile.csv (docs/profiling.md, "The CSV"; see foldsim_profile_table.py). Two views:
  --event LABEL           rows: the RTL paths that have the event; columns: the sample intervals. A counting
                          event (acc, a histogram bin given as label[k]) shows its rate in each interval (count /
                          target cycles); val, max and min show the sampled value.
  --at CYCLE|last         rows: RTL paths; columns: every event label, at one sample. Each column is scaled to
                          its own largest value, so events of different magnitudes share one picture.
A cell an instance does not have is blank; a cell whose value is "absent" (an instance the run, the CSV's config,
leaves out) is hatched, never drawn as 0. A file with more than one configuration needs --config.
"""

import argparse
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import foldsim_profile_table as pt  # noqa: E402

CELL_W, CELL_H, LEFT, TOP = 26, 16, 260, 70


def colour(x):
    """0..1 -> a light-to-dark blue ramp (sequential)."""
    x = max(0.0, min(1.0, x))
    l = 96 - 66 * x
    return f"hsl(212,70%,{l:.1f}%)"


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def svg(path, title, rows, cols, cells, note, left=LEFT):
    """cells[(row, col)] = (shade 0..1 or None for absent, tooltip text); `left`: the width of the row labels.
    The column labels (rotated 60 degrees) get the room their longest needs below the title and note."""
    LEFT = left
    longest = max((len(str(c)) for c in cols), default=0)
    TOP = max(globals()["TOP"], 50 + int(5.5 * longest))
    width = max(LEFT + CELL_W * max(1, len(cols)) + 40 + 3 * longest, LEFT + 7 * max(len(note), len(title)) + 20)
    height = TOP + CELL_H * max(1, len(rows)) + 60
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" font-family="Verdana" '
           f'font-size="10">',
           '<defs><pattern id="absent" width="6" height="6" patternUnits="userSpaceOnUse" '
           'patternTransform="rotate(45)"><rect width="6" height="6" fill="#eee"/>'
           '<line x1="0" y1="0" x2="0" y2="6" stroke="#999" stroke-width="2"/></pattern></defs>',
           '<rect width="100%" height="100%" fill="white"/>',
           f'<text x="{LEFT}" y="18" font-size="13">{esc(title)}</text>',
           f'<text x="{LEFT}" y="34" fill="#666">{esc(note)}</text>']
    for j, c in enumerate(cols):
        x = LEFT + j * CELL_W + CELL_W / 2
        out.append(f'<text transform="translate({x:.1f},{TOP - 6}) rotate(-60)" fill="#444">{esc(c)}</text>')
    for i, r in enumerate(rows):
        y = TOP + i * CELL_H
        out.append(f'<text x="{LEFT - 6}" y="{y + CELL_H - 4}" text-anchor="end" fill="#222">{esc(r)}</text>')
        for j, c in enumerate(cols):
            if (r, c) not in cells:
                continue
            shade, tip = cells[(r, c)]
            fill = "url(#absent)" if shade is None else colour(shade)
            out.append(f'<g><title>{esc(tip)}</title><rect x="{LEFT + j * CELL_W}" y="{y}" width="{CELL_W - 1}" '
                       f'height="{CELL_H - 1}" fill="{fill}"/></g>')
    out.append("</svg>")
    with open(path, "w") as f:
        f.write("\n".join(out) + "\n")


def over_time(samples, label):
    pick = [s for s in samples if pt.column(s.label, s.kind) == label]
    if not pick:
        raise pt.ProfileError(f"no event labelled '{label}' (labels: "
                              f"{', '.join(sorted({pt.column(s.label, s.kind) for s in samples}, key=pt.natural))})")
    kinds = {s.kind for s in pick}
    rate = pt.counting(pick[0].kind)
    if any(pt.counting(k) != rate for k in kinds):
        raise pt.ProfileError(f"event '{label}' mixes counting and sampled kinds ({', '.join(sorted(kinds))})")
    vals, cols = {}, set()
    if rate:
        for cfg, event, rtl, _, t0, t1, n, r in pt.interval_rows(pick):
            col = f"{t0}-{t1}"
            cols.add((t0, t1, col))
            vals[(rtl, col)] = (None if n == pt.ABSENT else (float(r) if r != "" else 0.0),
                                f"{rtl}: {n} in target cycles [{t0}, {t1})" + ("" if n == pt.ABSENT else f", rate {r}"))
    else:
        prev = {}
        for s in pick:
            t0 = prev.get(s.rtl, 0)
            col = f"{s.cycle}"
            cols.add((t0, s.cycle, col))
            vals[(s.rtl, col)] = (s.value, f"{s.rtl}: {s.kind} {pt.show(s.value)} at target cycle {s.cycle}")
            prev[s.rtl] = s.cycle
    cols = [c for _, _, c in sorted(cols)]
    rows = sorted({k[0] for k in vals}, key=pt.natural)
    top = max((v for v, _ in vals.values() if v is not None), default=0) or 1
    cells = {k: (None if v is None else v / top, tip) for k, (v, tip) in vals.items()}
    unit = "rate (count / target cycle)" if rate else f"{pick[0].kind} value"
    return rows, cols, cells, f"{unit}; darkest = {top:.6g}; hatched = absent at this configuration"


def at_cycle(samples, at):
    cycles = sorted({s.cycle for s in samples})
    t = cycles[-1] if at == "last" else int(at)
    if t not in cycles:
        raise pt.ProfileError(f"no sample at target cycle {t} (samples at {', '.join(map(str, cycles[:12]))}"
                              f"{' ...' if len(cycles) > 12 else ''})")
    pick = [s for s in samples if s.cycle == t]
    cols = sorted({pt.column(s.label, s.kind) for s in pick}, key=pt.natural)
    rows = sorted({s.rtl for s in pick}, key=pt.natural)
    top = defaultdict(int)
    for s in pick:
        if s.value is not None:
            top[pt.column(s.label, s.kind)] = max(top[pt.column(s.label, s.kind)], s.value)
    cells = {}
    for s in pick:
        col = pt.column(s.label, s.kind)
        shade = None if s.value is None else (s.value / top[col] if top[col] else 0.0)
        cells[(s.rtl, col)] = (shade, f"{s.rtl}:{col} = {pt.show(s.value)} ({s.kind}) at target cycle {t}")
    return rows, cols, cells, f"at target cycle {t}; each column scaled to its own largest value; hatched = absent"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("profile")
    view = ap.add_mutually_exclusive_group(required=True)
    view.add_argument("--event", help="one event label (a histogram bin as label[k]) over time")
    view.add_argument("--at", help="every event at one sample: a target cycle, or last")
    ap.add_argument("--config", help="the configuration to show (required when the file holds several)")
    ap.add_argument("-o", "--output", required=True, help="SVG file")
    ap.add_argument("--title")
    a = ap.parse_args(argv)
    try:
        samples = pt.load(a.profile)
        configs = sorted({s.config for s in samples})
        if a.config is not None:
            if a.config not in configs:
                raise pt.ProfileError(f"no configuration '{a.config}' (configurations: {', '.join(configs)})")
            samples = [s for s in samples if s.config == a.config]
        elif len(configs) > 1:
            raise pt.ProfileError(f"{len(configs)} configurations in the file; choose one with --config "
                                  f"({', '.join(configs)})")
        if not samples:
            raise pt.ProfileError("no samples")
        cfg = samples[0].config
        rows, cols, cells, note = over_time(samples, a.event) if a.event else at_cycle(samples, a.at)
        what = f"event {a.event}" if a.event else f"all events at {a.at}"
        title = a.title or f"{what}" + ("" if cfg == "-" else f", configuration {cfg}")
        svg(a.output, title, rows, cols, cells, note, left=max(LEFT, 12 + 6 * max((len(r) for r in rows), default=0)))
    except (pt.ProfileError, OSError, ValueError) as ex:
        sys.exit(f"foldsim_profile_heatmap: {ex}")
    print(f"foldsim_profile_heatmap: {len(rows)} rows x {len(cols)} columns -> {a.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
