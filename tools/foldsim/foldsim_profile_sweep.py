#!/usr/bin/env python3
"""foldsim_profile_sweep.py: one FoldScout image run over every configuration of a space, each run's profile decoded,
and the C13 profile matrix built from them (FOLDSIM_PROFILE, C13; with a run-time value, the backends of C12).

    foldsim_profile_sweep.py --json IMG/foldsim_sim.json --param Leaf=1,2,4 [--param value=0,1] | --space S.toml
        (--run CMD | --run-all CMD) --out DIR [--profile-file PATTERN] [--decode ARGS] [--jobs N] [--resume]
        [--matrix F] [--sensitivity F] [--heatmap F.svg] [--diff F --base A --against B] [--select RE] [--dry-run]

The space: the product of its parameters' values, the first parameter slowest (--param NAME=v,v,... in order, or the
[[parameter]] entries of a foldsim_profile_search.py TOML). A configuration is named NAME=v;NAME=v in that order.
A --space TOML with [[point]] entries (NAME = v for every parameter, each value one of the parameter's) runs those
configurations only, in their order, instead of the product (foldscout_dse_bo.py suggest --out-space writes one).

The runner (nothing here is keyed to a design or a host; the user says how a run is made):
  --run CMD      once per configuration, in DIR/<index>/ (index from 1, the space's order). CMD is a shell command;
                 {dir}, {index}, {config} and {NAME} for each parameter are replaced. It leaves the profile stream at
                 --profile-file (default {dir}/profile.bin). --jobs N runs N at once. Also {index0} (from 0) and
                 {name} (--name, below).
  --run-all CMD  once for the whole space, in DIR (a host that applies the configurations one after another, as
                 foldsim_prof_host --counts a,b,... does). {dir}, {configs} (the names, '|'-joined) and
                 {all_NAME} (each parameter's values in run order, comma-joined) are replaced, and {names}: each run's
                 --name TEMPLATE (the host's own name of a configuration, default {config}), joined by --sep (default
                 ';'). It leaves run i's stream at --profile-file with {index} = i, {index0} = i - 1 and {name} (default
                 {dir}/profile{index}.bin).
A run whose command fails, or whose profile is missing or empty, stops the sweep by name.

Decoding: foldsim_profile.py decode --json IMG --config <name> plus --decode ARGS, ARGS a template with the same
{NAME} fields. The default: --counts NAME=v,... of every parameter but `value`, and --value v if there is a parameter
`value` (the image's run-time counts and run-time value; foldsim_profile.py refuses a name the image does not have). A
space whose parameters are not the image's (a size the host maps to counts) gives its own --decode. Each decoded run
is DIR/<index>.csv. --resume keeps a run whose decoded CSV exists.

Then foldsim_profile_matrix.py over the decoded runs, with the outputs asked for (as that tool takes them). --dry-run
prints the commands and runs nothing.
"""

import argparse
import concurrent.futures
import itertools
import os
import shlex
import subprocess
import sys
import tomllib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import foldsim_profile_matrix as pm  # noqa: E402


class SweepError(Exception):
    pass


def points_of(space, toml):
    """The [[point]] entries of a --space TOML as value tuples in the space's order, or None (the product)."""
    if not toml:
        return None
    with open(toml, "rb") as f:
        pts = tomllib.load(f).get("point")
    if not pts:
        return None
    names = [n for n, _ in space]
    out = []
    for p in pts:
        if sorted(map(str, p)) != sorted(names):
            raise SweepError(f"{toml}: every [[point]] gives exactly the parameters {', '.join(names)} ({p})")
        t = tuple(str(p[n]) for n in names)
        for (n, vs), v in zip(space, t):
            if v not in vs:
                raise SweepError(f"{toml}: a [[point]] has {n} = {v}, not one of the parameter's values")
        out.append(t)
    if len(set(out)) != len(out):
        raise SweepError(f"{toml}: a [[point]] is listed twice")
    return out


def space_of(params, toml):
    if bool(params) == bool(toml):
        raise SweepError("give the space by --param NAME=v,v,... or by --space TOML (one of them)")
    out = []
    if toml:
        with open(toml, "rb") as f:
            cfg = tomllib.load(f)
        for p in cfg.get("parameter", []):
            if "name" not in p or not p.get("values"):
                raise SweepError(f"{toml}: every [[parameter]] needs a name and values ({p})")
            out.append((str(p["name"]), [str(v) for v in p["values"]]))
    else:
        for item in params:
            name, eq, vals = item.partition("=")
            vs = [v for v in vals.split(",") if v]
            if not eq or not name or not vs:
                raise SweepError(f"--param {item}: not NAME=v,v,...")
            out.append((name, vs))
    if not out:
        raise SweepError("the space has no parameters")
    names = [n for n, _ in out]
    if len(set(names)) != len(names):
        raise SweepError("a parameter is named twice")
    for n, vs in out:
        if len(set(vs)) != len(vs):
            raise SweepError(f"parameter {n} lists a value twice")
        for v in vs:
            if any(c in v for c in ";=|, ") or not v:
                raise SweepError(f"parameter {n}: value '{v}' (no ; = | , or space in a value)")
        if any(c in n for c in ";=|{} ,"):
            raise SweepError(f"parameter name '{n}' (no ; = | , {{ }} or space)")
    return out


def fill(template, fields, what):
    try:
        return template.format(**fields)
    except KeyError as ex:
        raise SweepError(f"{what}: no field {{{ex.args[0]}}} (fields: {', '.join(sorted(fields))})") from None
    except (IndexError, ValueError) as ex:
        raise SweepError(f"{what}: {ex} in '{template}'") from None


def default_decode(names):
    counts = ",".join(f"{n}={{{n}}}" for n in names if n != "value")
    return (f"--counts {counts}" if counts else "") + (" --value {value}" if "value" in names else "")


def sh(cmd, cwd, log):
    with open(log, "w") as f:
        r = subprocess.run(cmd, shell=True, cwd=cwd, stdout=f, stderr=subprocess.STDOUT)
    return r.returncode


def tail(path, n=5):
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-n:]).rstrip()
    except OSError:
        return ""


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", required=True, help="the image's foldsim_sim.json")
    ap.add_argument("--param", action="append", default=[], metavar="NAME=v,v,...")
    ap.add_argument("--space", help="a TOML with [[parameter]] entries (foldsim_profile_search.py's)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", help="the command of one run (a configuration)")
    g.add_argument("--run-all", help="the command of every run at once")
    ap.add_argument("--out", required=True)
    ap.add_argument("--profile-file", help="where a run leaves its stream (a template)")
    ap.add_argument("--decode", help="the decode arguments of a run (a template); default from the parameters")
    ap.add_argument("--name", default="{config}", help="the host's name of a configuration (a template)")
    ap.add_argument("--sep", default=";", help="--run-all: what joins the names in {names}")
    ap.add_argument("--jobs", type=int, default=1)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    for o in ("--matrix", "--sensitivity", "--heatmap", "--diff", "--base", "--against", "--select", "--title"):
        ap.add_argument(o)
    a = ap.parse_args(argv)
    try:
        space = space_of(a.param, a.space)
        names = [n for n, _ in space]
        if not os.path.isfile(a.json):
            raise SweepError(f"--json {a.json}: no such file")
        points = points_of(space, a.space) or list(itertools.product(*[v for _, v in space]))
        out = os.path.abspath(a.out)
        runs = []
        for i, p in enumerate(points, 1):
            kv = dict(zip(names, p))
            name = ";".join(f"{n}={v}" for n, v in kv.items())
            d = os.path.join(out, str(i))
            fields = dict(kv, dir=d if a.run else out, index=i, index0=i - 1, config=name)
            fields["name"] = fill(a.name, fields, "--name")
            prof = fill(a.profile_file or ("{dir}/profile.bin" if a.run else "{dir}/profile{index}.bin"), fields,
                        "--profile-file")
            dec = fill(a.decode if a.decode is not None else default_decode(names), dict(kv), "--decode")
            runs.append(dict(i=i, name=name, host=fields["name"], kv=kv, dir=d, fields=fields, profile=os.path.abspath(prof),
                             csv=os.path.join(out, f"{i}.csv"), decode=shlex.split(dec)))
        hosts = [r["host"] for r in runs]
        if len(set(hosts)) != len(hosts):
            raise SweepError(f"--name gives two configurations one name ({next(h for h in hosts if hosts.count(h) > 1)})")
        todo = [r for r in runs if not (a.resume and os.path.isfile(r["csv"]))]
        matrix_args = [r["csv"] for r in runs]
        for o in ("matrix", "sensitivity", "heatmap", "diff", "base", "against", "select", "title"):
            if getattr(a, o):
                matrix_args += [f"--{o}", getattr(a, o)]
        decoder = [sys.executable, os.path.join(HERE, "foldsim_profile.py"), "decode", "--json",
                   os.path.abspath(a.json)]
        if a.dry_run:
            if a.run_all and todo:
                print("run-all:", fill(a.run_all, all_fields(runs, names, out, a.sep), "--run-all"))
            for r in todo:
                if a.run:
                    print(f"run {r['i']} ({r['name']}):", fill(a.run, r["fields"], "--run"))
                print(f"decode {r['i']}:", shlex.join(decoder + [r["profile"], "--config", r["name"], *r["decode"],
                                                                 "-o", r["csv"]]))
            print("matrix:", shlex.join(["foldsim_profile_matrix.py", *matrix_args]))
            return
        os.makedirs(out, exist_ok=True)
        print(f"foldsim_profile_sweep: {len(runs)} configurations ({', '.join(f'{n} {len(v)}' for n, v in space)}); "
              f"{len(todo)} to run", flush=True)
        if todo and a.run_all:
            # Every run of the space, also those --resume keeps: the host applies them in order.
            log = os.path.join(out, "run_all.log")
            for r in runs:
                if os.path.exists(r["profile"]) and r in todo:
                    os.remove(r["profile"])
            if sh(fill(a.run_all, all_fields(runs, names, out, a.sep), "--run-all"), out, log):
                raise SweepError(f"--run-all failed ({log}):\n{tail(log)}")
        if todo and a.run:
            def one(r):
                os.makedirs(r["dir"], exist_ok=True)
                if os.path.exists(r["profile"]):
                    os.remove(r["profile"])
                log = os.path.join(r["dir"], "run.log")
                return r, sh(fill(a.run, r["fields"], "--run"), r["dir"], log), log
            with concurrent.futures.ThreadPoolExecutor(max(1, a.jobs)) as ex:
                failed = [(r, log) for r, rc, log in ex.map(one, todo) if rc]
            if failed:
                r, log = failed[0]
                raise SweepError(f"run {r['i']} ({r['name']}) failed ({log}){' and ' + str(len(failed) - 1) + ' more' if len(failed) > 1 else ''}:\n{tail(log)}")
        for r in todo:
            if not os.path.isfile(r["profile"]) or not os.path.getsize(r["profile"]):
                raise SweepError(f"run {r['i']} ({r['name']}) left no profile at {r['profile']}")
            p = subprocess.run(decoder + [r["profile"], "--config", r["name"], *r["decode"], "-o", r["csv"]],
                               capture_output=True, text=True)
            if p.returncode:
                raise SweepError(f"run {r['i']} ({r['name']}): decode failed: {p.stderr.strip()}")
            print(f"  {r['i']} {r['name']}: {sum(1 for _ in open(r['csv'])) - 1} lines", flush=True)
    except (SweepError, OSError, tomllib.TOMLDecodeError) as ex:
        sys.exit(f"foldsim_profile_sweep: {ex}")
    if len(matrix_args) > len(runs):
        pm.main(matrix_args)


def all_fields(runs, names, out, sep):
    f = {f"all_{n}": ",".join(r["kv"][n] for r in runs) for n in names}
    f.update(dir=out, configs="|".join(r["name"] for r in runs), names=sep.join(r["host"] for r in runs))
    return f


if __name__ == "__main__":
    main()
