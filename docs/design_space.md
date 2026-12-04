# Exploring a design space: pruning and Bayesian optimisation

FoldScout builds one image that runs every configuration of a design space on the card (the run-time counts,
values and sizes of `foldsim_sim.json`'s `foldscout` table). FoldSim's profiles (FOLDSIM_PROFILE) give the exact RTL counters of
each run. Two host tools use them to decide which configurations to run, and a third compares the two:

| Tool | Switch | What it does |
|---|---|---|
| `foldscout_dse_prune.py` | `FOLDSCOUT_DSE_PRUNE` | Profile-guided pruning. A few probe configurations run first. General rules on their counters discard the configurations shown to be wasteful, each with a written reason. The kept set is swept exhaustively. |
| `foldscout_dse_bo.py` | `FOLDSCOUT_DSE_BO` | Bayesian optimisation. Given the profiles run so far, it names the next configurations to run. Methods: single-objective `gp`, `rf`, `gp-size`; multi-objective (the Pareto front) `parego`, `ehvi`. |
| `foldscout_dse_compare.py` | both | The evaluation: pruning, random order and every BO method over a space whose every configuration has a profile (the ground truth). It reports runs to the best, runs to the whole front, and whether the method knows it is done. |
| `foldscout_dse_space.py` | either | The shared module: the space file, the run lists given to the sweep, the profiles' objective, the Pareto front and hypervolume. |

All are host tools only, off unless asked for, and need `FOLDSCOUT_ENABLE=ON`. Without a switch its tools are
neither built nor installed, and nothing else changes. The BO tool needs numpy, scipy and scikit-learn (installed by
`pip install scikit-optimize`) and refuses to run, naming the missing package, without them; pruning needs nothing
beyond Python. `FOLDSCOUT_DSE_BO_PYTHON` names the Python that has them for the tests (lit feature `dse_bo_deps`).

## The space file

Every tool reads one TOML. Each tool reads only its own tables and ignores the others.

```toml
[[parameter]]            # each parameter's values, the cheapest first
name = "VX_CFG_NUM_CORES"
values = [1, 2, 4]
[[parameter]]
name = "VX_CFG_NUM_THREADS"
values = [4, 8, 16, 32]
[objective]              # the summed metric of the matching events (rate per target cycle for counting kinds)
events = "g_sockets_0\\..*scheduler:cycles_r$"
sense = "min"
[size]                   # optional: the front's other axis, an arithmetic expression of the parameters
expr = "VX_CFG_NUM_CORES * VX_CFG_NUM_THREADS"
[probe]                  # pruning only: corners, or grid:K
policy = "corners"
[[rule]]                 # pruning only: unused | idle | saturate (foldscout_dse_prune.py --help)
name = "flat"
kind = "saturate"
parameter = "*"
```

Configurations are named `NAME=v;NAME=v` in the parameters' order, as `foldsim_profile_sweep.py` names them. Its
`--space` takes a box (one value list per parameter: the product is run) or explicit `[[point]]` entries (only those
are run). The tools write both forms.

## Pruning

```sh
foldscout_dse_prune.py probe --space S.toml --probe-space probe.toml
foldsim_profile_sweep.py --json IMG/foldsim_sim.json --space probe.toml --run CMD --out probes
foldscout_dse_prune.py prune probes/*.csv --space S.toml --kept-space kept.toml --pruned pruned.csv
foldsim_profile_sweep.py --json IMG/foldsim_sim.json --space kept.toml --run CMD --out kept
```

The result rests on the rules' premises: each parameter is monotone between probed values, and the probes reach the
other parameters. When those hold, the best configuration and the whole front are in the kept set, and the user knows
the search is finished once the kept set has run. `--validate-sample K` lists pruned configurations, with their
dominators, to run as a check. `replay` (development) checks a pruning against a full truth table.

## Bayesian optimisation

The tool is stateless: the profiles given are the state. Each round asks for the next configurations, runs them,
and asks again:

```sh
foldscout_dse_bo.py suggest runs/*.csv --space S.toml --method ehvi --count 4 --seed 1 --out-space next.toml
foldsim_profile_sweep.py --json IMG/foldsim_sim.json --space next.toml --run CMD --out round3
foldscout_dse_bo.py front runs/*.csv round3/*.csv --space S.toml
```

The method, the count, the seed and `--initial` (random suggestions until that many configurations have run;
default 10) are the user's. The tool chooses nothing automatically, and it never knows when the front is complete:
the user decides when to stop (`front` prints the front so far and its hypervolume). Each parameter is modelled by
its value position. The acquisition is taken over every candidate not yet run, or over 2,000 drawn at random when
there are more; `--count > 1` picks by the kriging believer.

## The seam: prune, then BO over the kept set

The kept set that pruning writes is a candidate set for BO:

```sh
foldscout_dse_prune.py prune probes/*.csv --space S.toml --kept-space kept.toml
foldscout_dse_bo.py suggest probes/*.csv --space S.toml --within kept.toml --method ehvi --count 4
```

BO then suggests only kept configurations, and the probes' profiles still inform its model. This combination is
provided but not tuned or evaluated yet (phase 3 investigates it on several cores and accelerators).
`foldscout_dse_compare.py` runs it as the methods `prune-bo-<m>` (every probe's profile given) and
`prune-bo-kept-<m>` (only the profiles of the probes in the kept set given); both count the probes and BO's runs.

## What the comparison shows so far

Development measurement on generated test designs (`test/Driver/Inputs/profile/prune_gen.py`), not a real design.

- Pruning kept the best configuration and the whole front in all 120 cases of the two design families whose
  structure the rules assume, up to 907,200 configurations. It pruned a median 96 to 99.6 % of each space. Designs
  built with a dip no probe can see are not safe; the replay flags them.
- Over 18 generated designs of 1,440 to 322,560 configurations, with 3 seeds and at most 1,000 runs per BO run:
  - Every BO method reaches a best configuration in a median of 14 to 25 runs, far fewer than pruning (a median 7.5 %
    of the space).
  - The single-objective methods rarely find the whole front (11 or 12 of 54 runs).
  - EHVI finds the whole front in 40 of 54 runs, at a median of about a tenth of pruning's run count, and ParEGO in
    27 of 54. Every EHVI miss is on a space of 10^4 configurations or more.
  - BO never knows whether it has the whole front. Pruning had it in every design, knows when it is done, and gives a
    reason for every cut. Pruning's claim is safety and a stopping point, not fewer runs.
- On design D's 24 configurations nothing is pruned, which is correct: every resource speeds the workload up. The
  space is too small to separate the methods: every one needs 22 to 24 runs for the whole front of 8.

## Tests

`test/Driver/dse-prune.test` (pruning, by hand and on generated designs), `test/Driver/dse-bo.test` (every BO method
on a small space with the profiles standing in for the runs, both multi-objective methods returning the front, the
seam, the comparison, refusals), `test/Driver/dse-prune-off.test` and `test/Driver/dse-bo-off.test` (the switches
off).
