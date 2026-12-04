# -*- Python -*-

import os
import shutil

import lit.formats
from lit.llvm import llvm_config

config.name = "foldsim"
config.test_format = lit.formats.ShTest(execute_external=False)
config.suffixes = [".mlir", ".test"]
config.test_source_root = os.path.dirname(__file__)
config.test_exec_root = os.path.join(config.foldsim_obj_root, "test")
config.excludes = ["CMakeLists.txt", "lit.cfg.py", "lit.site.cfg.py", "Inputs"]

llvm_config.use_default_substitutions()
llvm_config.with_environment("PATH", config.llvm_tools_dir, append_path=True)
# FOLDSIM_SLOT_SEGMENTS: run the suite with slot-table decoders (foldsim-fold-static).
# FOLDSIM_VMEM_RING_CLASS_CONTROL: run it with vmem-ring-class-control.
llvm_config.with_system_environment(["FOLDSIM_SLOT_SEGMENTS", "FOLDSIM_SLOT_MIN_INDEX_BITS",
                                     "FOLDSIM_VMEM_RING_CLASS_CONTROL"])
# The CIRCT tools (circt-verilog, circt-opt, firtool) of the CIRCT foldsim is
# built against, ahead of the LLVM tools: a CIRCT built on its own has them
# in a directory of its own.
if config.circt_tools_dir and config.circt_tools_dir != config.llvm_tools_dir:
    llvm_config.with_environment("PATH", config.circt_tools_dir, append_path=True)
# The driver's Python tools beside it (foldsim_manifest.py, foldsim_gate.py, ...).
config.substitutions.append(("%foldsim_tools", config.foldsim_tools_dir))
# The FPGA shell as the build stages it (shell/: rtl, include, emul, test).
config.substitutions.append(("%foldsim_shell", os.path.join(config.foldsim_obj_root, "share", "foldsim", "shell")))
llvm_config.add_tool_substitutions(["foldsim-opt", "foldsim"],
                                  [config.foldsim_tools_dir])
# FoldScout (FOLDSCOUT_ENABLE at configuration): its tool and its tests.
if str(config.foldscout).upper() in ("ON", "1", "TRUE", "YES"):
    config.available_features.add("foldscout")
    llvm_config.add_tool_substitutions(["foldscout"], [config.foldsim_tools_dir])
# FOLDSCOUT_MULTISCHED (an extension of FoldScout at configuration): separate schedules for run-time enables.
if str(getattr(config, "foldscout_multisched", "")).upper() in ("ON", "1", "TRUE", "YES"):
    config.available_features.add("foldscout_multisched")
# FOLDSCOUT_PR (an extension of FoldScout at configuration): a class's backends as reconfigurable regions.
if str(getattr(config, "foldscout_pr", "")).upper() in ("ON", "1", "TRUE", "YES"):
    config.available_features.add("foldscout_pr")
# FOLDSCOUT_DSE_PRUNE (an extension of FoldScout at configuration): profile-guided design-space pruning.
if str(getattr(config, "foldscout_dse_prune", "")).upper() in ("ON", "1", "TRUE", "YES"):
    config.available_features.add("foldscout_dse_prune")
# FOLDSCOUT_DSE_BO (an extension of FoldScout at configuration): Bayesian optimisation over design spaces; the tests
# run it with FOLDSCOUT_DSE_BO_PYTHON (%dse_bo_python), feature dse_bo_deps when that Python has its packages.
if str(getattr(config, "foldscout_dse_bo", "")).upper() in ("ON", "1", "TRUE", "YES"):
    config.available_features.add("foldscout_dse_bo")
_bo_py = getattr(config, "foldscout_dse_bo_python", "") or "python3"
config.substitutions.append(("%dse_bo_python", _bo_py))
# With FOLDSCOUT_DSE_BO on, the packages are promised: a probe that fails is a lit error naming why (the Python, a
# package missing, or the timeout), never a silent skip of the BO tests. (A loaded host once took the probe past
# 60 s: dse-bo.test went UNSUPPORTED; the timeout is now 600 s.) Off, it only sets the feature when it can.
import subprocess as _sp
_bo_on = "foldscout_dse_bo" in config.available_features
_bo_probe = ("import importlib.util, sys\n"
             "missing = [m for m in ('numpy', 'scipy', 'sklearn') if importlib.util.find_spec(m) is None]\n"
             "if missing: print(' '.join(missing)); sys.exit(1)\n"
             "import numpy, scipy, sklearn\n")
_bo_why = None
try:
    _r = _sp.run([_bo_py, "-c", _bo_probe],
                 capture_output=True, text=True, timeout=600 if _bo_on else 60)
    if _r.returncode == 0:
        config.available_features.add("dse_bo_deps")
    elif _r.stdout.strip():
        _bo_why = "missing package(s): " + _r.stdout.strip()
    else:
        _bo_why = "import failed: " + (_r.stderr.strip().splitlines() or ["exit %d" % _r.returncode])[-1]
except OSError as _e:
    _bo_why = "cannot run it: %s" % _e
except _sp.TimeoutExpired:
    _bo_why = "the import of numpy, scipy, sklearn took over 600 s (host load?)"
if _bo_on and _bo_why:
    lit_config.fatal("FOLDSCOUT_DSE_BO=ON but its Python (FOLDSCOUT_DSE_BO_PYTHON=%s) cannot run the BO tests: %s"
                     % (_bo_py, _bo_why))

# The simulation tests build a simulator with firtool and run it with
# Verilator (FOLDSIM_VERILATOR at configuration).
if (config.verilator and os.path.isfile(config.verilator) and
        shutil.which("firtool", path=os.pathsep.join([config.circt_tools_dir, config.llvm_tools_dir]))):
    config.available_features.add("verilator")
    config.substitutions.append(("%verilator", config.verilator))

# FOLDSIM_PROFILE (at configuration): the target's out-of-band profiling (observers).
if str(getattr(config, "foldsim_profile", "")).upper() in ("ON", "1", "TRUE", "YES"):
    config.available_features.add("profile")

# FOLDSIM_HBM_LANES (at configuration): the direct-HBM lane flow (the [platform] hbm_* keys).
if str(getattr(config, "foldsim_hbm_lanes", "")).upper() in ("ON", "1", "TRUE", "YES"):
    config.available_features.add("hbm-lanes")

# foldsim_degree.py state --exact solves a 0-1 program with scipy (HiGHS):
# FOLDSIM_PYTHON, a python that has it, else python3 if it has it.
import subprocess
_py = os.environ.get("FOLDSIM_PYTHON") or shutil.which("python3")
if _py and subprocess.run([_py, "-c", "import scipy.optimize"],
                          capture_output=True).returncode == 0:
    config.available_features.add("scipy")
    config.substitutions.append(("%scipy_python", _py))

# A TOML manifest (foldsim --manifest x.toml) needs tomllib (Python 3.11+) or
# tomli (Ubuntu 22.04's Python 3.10: python3-tomli), in the python3 the driver runs.
if _py and subprocess.run([_py, "-c", "import importlib.util as u, sys; "
                           "sys.exit(0 if u.find_spec('tomllib') or u.find_spec('tomli') else 1)"],
                          capture_output=True).returncode == 0:
    config.available_features.add("toml")

# The Vivado Tcl tests run their script under tclsh with Vivado stubbed.
if shutil.which("tclsh"):
    config.available_features.add("tclsh")

# The DWARF tests of foldsim_profile_stacks.py build a small C program with -g using the host's cc (any ISA).
if shutil.which("cc"):
    config.available_features.add("cc")
