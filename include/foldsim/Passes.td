//===- Passes.td - foldsim passes --------------------------*- tablegen -*-===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// The passes that build a FAME-5 simulator from a flat design: cut the
// separately simulated models out of their parents, fuse models, thread each
// model's instances into one copy, and compose the copies over a token fabric.
//
//===----------------------------------------------------------------------===//

#ifndef FOLDSIM_PASSES
#define FOLDSIM_PASSES

include "mlir/Pass/PassBase.td"

def ExtractModels : Pass<"foldsim-extract-models", "::mlir::ModuleOp"> {
  let summary = "Cut the instances of separately simulated models out of a "
                "parent";
  let description = [{
    A simulator simulates each class of instances as a model of its own,
    connected to the others by channels. This pass removes the instances of
    the `models` modules from the flat `module`, leaving it with ports for
    what it exchanges with them, named `<instance>_<port>`:

    - An input of an instance becomes an output of the parent, unless inputs
      of the parent drive it, with constants: the instance is then connected
      to those directly. One that only constants drive becomes an output of
      no bits, a channel of tokens only.
    - An output of an instance becomes an input of the parent, but for the
      bits that are always the same constant in the model, which the parent
      uses instead. Those are found through wiring and through register bits
      whose next, reset and preset values, if any, are that constant. The
      inputs for the other bits are named `<instance>_<port>_<hi>_<lo>_`, or
      `<instance>_<port>_<bit>_` for one, when they are not all of them.

    Clock ports are left out, as models take their clock from the simulator.

    With `netlist`, the parent's own logic becomes `<module>_model`, and
    `<module>` becomes its netlist: a module of the parent's ports that only
    instantiates `<module>_model` and the models, wired as the parent wired
    them, with the `foldsim.netlist` attribute. Instances of the parent elsewhere
    stay valid, so a netlist can be cut out of its own parent in turn. A model
    output the parent's logic does not read then has no input on it, and a
    model input only constants drive is connected to them. With
    `direct-outputs` too, an output of the parent that is only wiring of
    models' outputs, inputs of the parent and constants is connected to them
    in the netlist, as a model input is: the parent's model does not pass it
    on (a port bundle of a child wired straight out of the top stays the
    child's).

    With `absorb-logic=N`, an input of a model that the parent drives with
    logic of at most N ops over models' outputs, inputs of the parent and the
    parent's state, the same logic for every instance of the model, is
    computed in the model instead: the model takes the logic's operands as
    inputs of its own. A model's input then comes from the models that
    produce its operands rather than from a hop through the parent's model.

    For the models `absorb-exclusive` names (globs), an input whose logic is
    over N ops takes the
    part of it that reaches that input alone: a value the parent's other
    logic, state or another input also reads stays in the parent, and the
    model takes it as an input. Logic copied per instance in the parent (each
    port's select in front of a per-port buffer that is a model) is then one
    copy in the model, however wide the shared logic behind it. A value that
    differs among the instances' logic (a constant index into a bus, an input
    one instance has padded with zeros) is then an input too, each instance's
    own.

    With `absorb-registers` too, that logic may pass through registers: a
    register whose value reaches only that input (its own next value aside) is
    moved into the model with the part of its next-value, reset and reset-value
    logic that reaches it alone, at most N ops in all, its clock the model's.
    A per-port pipeline register and the select in front of it are then one
    copy in the model, the register a state of it: the same register, updated
    from the same values every cycle.
  }];
  let options = [
    Option<"moduleName", "module", "std::string", "",
           "The parent to cut the models out of">,
    Option<"absorbLogic", "absorb-logic", "unsigned", "0",
           "Move logic of up to this many ops driving a model's input into "
           "the model">,
    ListOption<"absorbExclusive", "absorb-exclusive", "std::string",
               "The models (globs) whose inputs, over the limit, take the "
               "part of the logic that reaches the input alone">,
    Option<"absorbRegisters", "absorb-registers", "bool", "false",
           "With absorb-exclusive: the logic a model input alone reads may "
           "pass through registers, which move into the model">,
    Option<"absorbRegisterLogic", "absorb-register-logic", "unsigned", "0",
           "With absorb-registers: the most ops a model input's logic through "
           "registers may take (0: absorb-logic's)">,
    ListOption<"models", "models", "std::string",
               "The modules simulated as separate models">,
    Option<"netlist", "netlist", "bool", "false",
           "Keep the parent as a netlist of its logic and the models">,
    Option<"directOutputs", "direct-outputs", "bool", "false",
           "With netlist: an output of the parent wired from models' outputs, "
           "inputs of the parent and constants only (no logic) is wired so in "
           "the netlist, not passed through the parent's model (whose output "
           "is then a constant no one reads)">,
    Option<"relayBroadcasts", "relay-broadcasts", "bool", "false",
           "With netlist (FoldScout): an input that every instance of a "
           "model of several instances wires from the same output of one "
           "model instance (a chain's end read back by every lane) is passed "
           "on by the parent's model, an output of it per instance, not "
           "read from that instance by each: under a run-time count the "
           "parent then reads the last instance kept, and no instance reads "
           "one the count leaves out">,
    ListOption<"inputBits", "input-bits", "std::string",
               "The inputs to take for the outputs of the models, as "
               "<instance>_<port>:<hi>:<lo>, to match an existing interface; "
               "the bits of such a port they leave out must be constants">,
    ListOption<"wholeInputs", "whole-inputs", "std::string",
               "(FoldScout) <instance>_<port>: these outputs of the models are "
               "taken whole, the bits that are constants in the model with "
               "them (which bits are constants follows a parameter: a port "
               "per run of the others would be other ports at another value)">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect",
    "circt::comb::CombDialect"
  ];
}

def FuseModels : Pass<"foldsim-fuse-models", "::mlir::ModuleOp"> {
  let summary = "Simulate pairs of connected models of a netlist as one model";
  let description = [{
    For each group `A+B` of `groups`, the instances of `A` and `B` in the
    netlist `module` (as `foldsim-extract-models` with `netlist` leaves it) are
    paired, each `A` with the one `B` it exchanges bits with, and each pair is
    replaced by an instance of one flat model, `A_B`, of both models' logic.
    An input of one wired only from the other's outputs and constants, alike
    in every pair, is connected inside it; the other inputs and every output
    are its ports, named `<model>_<port>`. Both models' clocks must be the
    same clock.

    A combinational path from one model through the other and back is then a
    path inside one model, which a thread follows in one host cycle, rather
    than a round trip through the channels between two models. The pair is
    one copy of each model's logic, threaded as before.
  }];
  let options = [
    Option<"moduleName", "module", "std::string", "",
           "The netlist the models are instantiated in">,
    ListOption<"groups", "groups", "std::string",
               "The pairs of models to fuse, as <A>+<B>">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect",
    "circt::comb::CombDialect"
  ];
}

def Compose : Pass<"foldsim-compose", "::mlir::ModuleOp"> {
  let summary = "Compose a simulator of threaded models from a netlist";
  let description = [{
    Builds the simulator of the netlist `module` (as `foldsim-extract-models`
    with `netlist` leaves it): the netlists it instantiates are inlined, the
    instances of each model are threaded into one module (`foldsim-fame5` with
    `clock-enable` and `thread-index`), and every channel between them is
    built in one fabric, in the module `sim`:

    - `hostClock` and `hostReset`; for each input `x` of the netlist but its
      clock, the channel `x_valid`, `x_ready`, `x_bits`, and for each output
      `y`, `y_valid`, `y_ready`, `y_bits` (no bits port for no bits).
    - Each output of a model, or input of the netlist, is a producer of
      tokens: every thread of it has two slots, written in turn, and a count
      of tokens written. A token is taken by each input it feeds, which counts
      the tokens it has read from it; the producer is ready while every reader
      has read all but at most one of them: a two-entry latency-insensitive
      channel, with fan-out, so a model's outputs reach their inputs on the
      next host cycle.
    - An input reads its bits from the producers its netlist wiring gives,
      for each thread; it is valid when all of them have a token for it. A
      producer whose readers are all threaded inputs that read it for every
      thread the same way keeps its slots in a memory, read at the reader's
      thread; any other, in registers.
    - An input of the netlist that is exactly one input of a model of one
      instance, and an output of one that is exactly one of the netlist's
      outputs, are connected directly: the shell around the simulator drives
      and takes them, with valid and ready that depend on its state alone.
  }];
  let options = [
    Option<"moduleName", "module", "std::string", "",
           "The netlist to simulate">,
    Option<"simName", "sim", "std::string", "\"foldsim_sim\"",
           "The name of the simulator module">,
    Option<"readySchedule", "ready-schedule", "bool", "true",
           "Advance each model to a thread whose inputs are all there, "
           "rather than to the next in turn">,
    ListOption<"relayModels", "relay", "std::string",
               "Models whose channels to and from other models get a relay "
               "stage, or pairs <model>:<model> whose channels between them "
               "do: four slots, the token written a host cycle after it is "
               "taken, and each side seeing the other's count a host cycle "
               "late, so every signal between the two sides is registered">,
    Option<"regionLoads", "region-loads", "unsigned", "0",
           "Thread each model with regions of at most this many loads, as "
           "`foldsim-fame5`'s `region-loads`">,
    Option<"registeredState", "registered-state", "bool", "false",
           "Thread each model with its state read a host cycle ahead, as "
           "`foldsim-fame5`'s `registered-state`">,
    Option<"commitSelect", "commit-select", "bool", "false",
           "Commit a single thread's state by select, as `foldsim-fame5`'s "
           "`commit-select`">,
    Option<"domains", "domains", "bool", "false",
           "Emit the simulator as a tree of domains, one module per domain "
           "nested as the class tree: a netlist's domain holds its model, "
           "the channels between it and its children and the domains of "
           "what it instantiates; a class without a netlist is a domain of "
           "its own. A domain is `<sim>_<name>`, its instance `<name>_dom`; "
           "domain boundaries are module ports, kept in synthesis where a "
           "relayed channel crosses them">,
    Option<"stateStages", "state-stages", "unsigned", "1",
           "Thread each model with this many host cycles to its state's "
           "write, as `foldsim-fame5`'s `state-stages`">,
    Option<"stagedRamWrites", "staged-ram-writes", "bool", "false",
           "Thread each model with its registered-read memories written a "
           "host cycle late too, as `foldsim-fame5`'s `staged-ram-writes`">,
    Option<"pipelineMultipliers", "pipeline-multipliers", "bool", "false",
           "Thread each model with its multipliers' state pipelined at their "
           "inputs, as `foldsim-fame5`'s `pipeline-multipliers`">,
    Option<"compactStaging", "compact-staging", "bool", "false",
           "Thread each model with compact staging, as `foldsim-fame5`'s "
           "`compact-staging`">,
    Option<"foldPipelines", "fold-pipelines", "bool", "false",
           "Thread each model with its fixed-latency pipelines folded, as "
           "`foldsim-fame5`'s `fold-pipelines`">,
    Option<"idleSlots", "idle-slots", "bool", "false",
           "Thread each model picked in turn with idle host cycles in its "
           "turns where it has too few threads, as `foldsim-fame5`'s "
           "`idle-slots`">,
    Option<"pipelineDepth", "pipeline-depth", "unsigned", "0",
           "Thread each model with its deep state cones split over two host "
           "cycles, as `foldsim-fame5`'s `pipeline-depth`">,
    Option<"unreverseAddresses", "unreverse-addresses", "bool", "false",
           "Thread each model with its memories addressed by their indices "
           "rather than reversed, as `foldsim-fame5`'s `unreverse-addresses`">,
    Option<"readPortDepth", "read-port-depth", "unsigned", "0",
           "Thread each model with its memories' deep registered-read "
           "addresses and enables computed partly a host cycle ahead, as "
           "`foldsim-fame5`'s `read-port-depth`">,
    Option<"memoryLoads", "memory-loads", "unsigned", "0",
           "Split a token memory of more than this many loads (bits read and "
           "written, times its depth in 32-entry LUTs) by bits into memories "
           "of at most that many, each with write registers of its own: one "
           "register no longer drives the address and enable pins of "
           "thousands of LUTs. Each model's memories and thread state are "
           "split the same way, as `foldsim-fame5`'s `memory-loads`. 0: no "
           "split">,
    Option<"channelDepth", "channel-depth", "unsigned", "2",
           "Slots per producer thread of a channel without a relay, a power of "
           "two: deeper channels give producers slack ahead of their readers "
           "at the cost of slot memory">,
    Option<"nest", "nest", "bool", "false",
           "Fold nested classes recursively, with every model picked in "
           "turn: number each class's threads so that the thread current on "
           "a host cycle is a child of its parent's current thread, a fixed "
           "offset of host cycles earlier (the parent's thread index the low "
           "digits of its children's); the order is recorded as "
           "`foldsim.thread_order`">,
    Option<"nestSkew", "nest-skew", "int", "-1",
           "With `nest`: host cycles from a parent's thread to its children's "
           "(negative: a hop of the channels between them, one host cycle, "
           "two behind a relay), rounded up to a multiple of the children's "
           "idle phases">,
    Option<"nestControl", "nest-control", "std::string", "\"local\"",
           "With `nest`: where a class's turns come from. The control tree "
           "gives each class its parent's position with a digit of its own "
           "above it that advances when the parent's wraps (the root's "
           "counts): `local`, each class counts those positions itself from "
           "the one the tree plans for the host cycle after reset (the same "
           "positions on nested folding's fixed schedule, nothing far feeding "
           "them); `wired`, its parent's controller brings them, registered "
           "once per level; `counters`, a counter of each class's own on a "
           "numbering rotated to keep the order">,
    ListOption<"nestOffsets", "nest-offsets", "std::string",
               "With `nest`: models current this many host cycles after "
               "the nested order, as <model>:<cycles> (a multiple of the "
               "model's idle phases), rather than their parent's offset and "
               "the skew">,
    ListOption<"copies", "copies", "std::string",
               "Models simulated by several threaded copies, as "
               "<model>:<count>: each copy simulates a contiguous range of "
               "the instances (with `nest`, the high digits of the thread "
               "index, so each copy's turn must be a multiple of the "
               "parent's), so a turn takes fewer host cycles">,
    Option<"commitEnable", "commit-enable", "bool", "false",
           "With `registered-state` and `commit-select`, and a class of "
           "several threads: a model of one thread takes every other host "
           "cycle and commits its state with the registered edge as clock "
           "enable, rather than by a select per bit">,
    Option<"blockStateDepth", "block-state-depth", "unsigned", "0",
           "With `registered-state`: the thread state of models of at least "
           "this many threads asks for block RAM (0: never)">,
    Option<"bankedTokens", "banked-tokens", "bool", "false",
           "Keep a producer's slots in a memory also when a reader takes, by "
           "thread, the same bits from different producers (a parent's port "
           "per child instance): the reader reads each producer's memory and "
           "selects the one of its thread, rather than every producer "
           "thread's slots being registers">,
    Option<"stagedTokens", "staged-tokens", "bool", "false",
           "Write each token into its slot a host cycle after it is taken, "
           "from registers of the token, its thread and slot, and forward it "
           "from them to a reader of that slot until then: the slots' write "
           "enables are registers, and a token is still readable on the next "
           "host cycle">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect",
    "circt::comb::CombDialect",
    "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def FoldStatic : Pass<"foldsim-fold-static", "::mlir::ModuleOp"> {
  let summary = "Fold a netlist of models into a statically scheduled simulator";
  let description = [{
    Builds the simulator `sim` of the netlist `module` (as
    `foldsim-extract-models` with `netlist` leaves it) on a schedule fixed at
    compile time. A target cycle is a frame of II host cycles; in each slot of
    the frame each class's copy evaluates one instance in one pass, in an
    order the compiler fixes. Each model must register its outputs: an
    output that depends on the model's inputs in the same cycle is a ready
    (or the root's own path to the environment), and orders evaluations
    within the frame.

    - A copy is the class's logic once, its registers memories of one entry
      per instance read into registers (read registers) at the slot's
      instance, and written straight from the logic at their write port. A
      class of one instance keeps its registers, enabled at its slot.
    - An output that depends only on the model's state (early) is written
      into its link at the producer's state pass with its next value, into
      the bank of the next frame. One that depends on an input, or on a
      memory's read data (late), is written in the frame it belongs to, at
      a pass of the producer placed before its readers: a ready pass that
      writes no state, or the state pass. With `ready-levels`, a class may
      have several ready passes, each writing the late outputs of one level
      once the inputs they depend on are written.
    - Every input of a copy is a read register: a link's read at the
      consumer's slot, a constant of the instance, or the netlist input of
      the frame.
    - A write reaches a read register loaded in its own host cycle
      (forwarded) or a read in it (taken around the read register) only
      where the schedule puts such a read of its entry there: each control
      is a fixed delay of the frame's position, so the compiler knows which
      reads meet which writes. A forward goes past the read register where
      the reader's logic behind it stays shallow, and bits several classes
      read are written to their links from one register of them, a host
      cycle after the pass: the producer's logic then ends at one register,
      not at every link and read register through the choices.
    - The netlist's inputs and outputs are token channels
      (`<port>_valid`, `_ready`, `_bits`): a frame starts when every input
      has its token and every output has room.

    Writes the schedule to `report` if given.
  }];
  let options = [
    Option<"moduleName", "module", "std::string", "",
           "The netlist to simulate">,
    Option<"simName", "sim", "std::string", "\"foldsim_sim\"",
           "The name of the simulator module">,
    Option<"regionBits", "region-bits", "unsigned", "512",
           "The most state or link bits a copy of the slot controls drives">,
    Option<"report", "report", "std::string", "",
           "A file to write the schedule to">,
    ListOption<"copies", "copies", "std::string",
               "Models simulated by several copies, as <model>:<count>: each "
               "copy simulates a contiguous range of the instances">,
    Option<"nest", "nest", "bool", "false",
           "Nested folding: each class's instances numbered by their "
           "parents', and the slot tables driven by a sequencer tree along "
           "the class tree, each class's sequencer a register from its "
           "parent's">,
    Option<"scheduleOnly", "schedule-only", "bool", "false",
           "Stop once the schedule is chosen and reported, building no "
           "simulator: a search over the copies compares their frames">,
    Option<"oneCycleLinks", "one-cycle-links", "bool", "true",
           "Forward a link's write to a read of the same entry in the same "
           "host cycle, so a reader's slot may follow its producer's directly">,
    Option<"overlapFrames", "overlap-frames", "bool", "true",
           "Decide the next frame before this one's outputs are pushed, "
           "counting the pushes still due, instead of after them">,
    Option<"interleaveCopies", "interleave-copies", "bool", "false",
           "Copies of a model take every k-th instance instead of a "
           "contiguous range, so a parent's children run on all copies at "
           "once rather than one after another on one">,
    ListOption<"specGroups", "spec-groups", "std::string",
               "Inputs the environment offers for either value of a select, "
               "as <output>=<valid>:<input>:...: each such input's token holds "
               "two values, the high one for <valid> and <output> both set in "
               "the frame before, and the environment's next tokens do not "
               "wait for that frame's <output>">,
    Option<"specDepth", "spec-depth", "unsigned", "1",
           "Frames of a select the environment's offers span: at 2, each "
           "spec-groups input's token holds four values, by the select of "
           "the frame before (low bit) and of the one before that, and the "
           "environment's next tokens wait for neither">,
    ListOption<"envSinks", "env-sinks", "std::string",
               "Outputs of the netlist that none of the environment's tokens "
               "depend on: they close no round trip through it">,
    Option<"shortLead", "short-lead", "bool", "false",
           "Decide a frame three host cycles before its first slot instead "
           "of four: the slot tables read the frame's position as the "
           "decision makes it, not a register of it">,
    Option<"profile", "profile", "bool", "false",
           "FOLDSIM_PROFILE: build the observers' taps and their drain. An "
           "observer (foldsim/Observers.h, checked by foldsim-observers) is "
           "state of its model that the target cannot read; each copy gives "
           "the sampled observers' values at its state passes, a row an "
           "instance, and the simulator moves the rows sampled at the target "
           "cycles `prof_mask` and `prof_phase` name (inputs, with "
           "`prof_enable`) onto a stream of 64-bit words (`prof_valid`, "
           "`prof_ready`, `prof_bits`) that never holds the target back: a "
           "row with no room is dropped and counted (`prof_lost`, "
           "`prof_lost_count`). No slot is added to the frame">,
    Option<"traceDepth", "trace-depth", "unsigned", "64",
           "FOLDSIM_PROFILE (C6): the records each trace record's queue of a "
           "copy holds (a power of two, at least 2)">,
    Option<"traceCompact", "trace-compact", "bool", "false",
           "FOLDSIM_PROFILE (C6c): trace records in batches (stream kind 7): "
           "a source's records bit-packed after one header with the first's "
           "target cycle and instance (the key), each later one's key a "
           "difference to the one before. Off: the stream is v1's">,
    Option<"traceBatch", "trace-batch", "unsigned", "16",
           "C6c, with trace-compact: the most records a batch (1 to 255)">,
    Option<"traceDeltaBits", "trace-delta-bits", "unsigned", "8",
           "C6c, with trace-compact: the bits of a record's key difference "
           "(signed; a difference that does not fit starts a batch)">,
    Option<"profileStall", "profile-stall", "bool", "false",
           "With profile and bubbles: never drop a row; the output prof_hold "
           "asks for bubbles while a sample queue is nearly full (the kernel "
           "holds `advance` low while it is high)">,
    Option<"holdAt", "hold-at", "bool", "false",
           "With profile and bubbles (C10): the simulator holds itself after "
           "a target cycle the host sets -- inputs `hold_at_enable` and "
           "`hold_at_cycle` (64 bits), outputs `hold_at_held` and "
           "`hold_at_frames` (the frames started since the simulator's "
           "reset, 64 bits) -- by `prof_hold` (the kernel holds `advance` "
           "low while it is high), raised only at a frame's boundary: held, "
           "exactly hold_at_cycle frames have started and every one of them "
           "has taken all its positions">,
    Option<"profileSelf", "profile-self", "bool", "false",
           "With profile: the simulator's own host cycles by cause (a position "
           "of a frame, idle for an input's token or an output's room, a "
           "bubble, of it the virtual memories' waits and the profile's own "
           "hold), one more source of the stream, sampled at the start of "
           "each sampled frame and at the first frame of a changed "
           "configuration (run-time counts, a selected value)">,
    Option<"profileSchedule", "profile-schedule", "int64_t", "-1",
           "FOLDSCOUT_MULTISCHED with profile-self (a schedule of several: "
           "enable-schedule's, schedule-keys' or the every-key schedule beside "
           "them): this schedule's number in the united simulator "
           "(-1: one schedule). The self record carries it (a field "
           "`schedule`, a constant of this schedule's simulator: the united "
           "one's the selected schedule's), and its `config` and `changes` "
           "fields whatever the run-time counts, so that every schedule's "
           "record has one layout">,
    Option<"profileTickBits", "profile-tick-bits", "unsigned", "16",
           "profile-self with no observer in any model: the bits of the "
           "self record's frame count (the observers' target-cycle counter's "
           "otherwise)">,
    Option<"profileReport", "profile-report", "std::string", "",
           "profile: a file to write the stream's sources to (JSON: each "
           "copy's instances and its row's fields)">,
    Option<"profileSpare", "profile-spare", "std::string", "",
           "FOLDSCOUT_PR spare lanes, with profile: CLASS:BITS,.. -- each "
           "copy of the class's row ends in BITS zero bits (the JSON's "
           "`spare`), the room a backend made later has for observers of "
           "its own beside this static part (profile-layout)">,
    Option<"profileStaticTick", "profile-static-tick", "std::string", "",
           "FOLDSCOUT_PR pin cut, with profile: CLASS,.. -- the copy's tap "
           "gives its row alone (no obs_valid, obs_inst, obs_tick): the "
           "simulator's top computes them from the copy's state3 and inst3 "
           "(the tap's delays, checked on the copy) and keeps each "
           "instance's target cycle in a store of its own (zero at the "
           "reset's sweep, one more at each state pass), as the copy's tick "
           "is; the stream is the same. Refused by name for a class whose "
           "passes are not the slot's (paged, PP, rings, pass split, idle "
           "skip) or whose tick is not the model's own count of one">,
    Option<"profileRowRead", "profile-row-read", "bool", "false",
           "With profile and bubbles: no queue of a copy's sampled rows. At "
           "each sampled frame's boundary the simulator holds itself "
           "(prof_hold) while every instance's row is read out of the "
           "observers' own stores (their read ports, taken while held) into "
           "a queue of two entries: threads x (1 + the row's words) host "
           "cycles of hold and more a sample, for the queue's memory">,
    ListOption<"profileRowStore", "profile-row-store", "std::string",
               "With profile: classes (globs on the model's name; a copy goes "
               "by its class's) as <glob>[:block|ultra]. A matching class of "
               "more than one instance keeps its observers in one row an "
               "instance of one memory (block RAM unless ultra is given), "
               "written whole at each state pass, instead of a store each. "
               "Needs a state gap of 4 (refused by name otherwise)">,
    Option<"profileLayout", "profile-layout", "std::string", "",
           "FOLDSCOUT_PR spare lanes, with profile: an earlier build's "
           "profile_sources.json; each copy it lists keeps that row: its "
           "fields at their bits, a field it lacks in its `spare` (refused "
           "by name beyond it), its width the same">,
    Option<"bubbles", "bubbles", "bool", "false",
           "An input `advance`: a host cycle it is low puts an idle slot (a "
           "bubble) into the frame where its position is decided; the frame "
           "goes on from where it stopped. No state, link or token moves in "
           "a bubble and the schedule is the same: its distances only grow. "
           "For a slot that waits on data, such as a target memory kept "
           "off-chip">,
    ListOption<"runtimeLatencies", "runtime-latencies", "std::string",
               "Folded pipelines whose latency is a run-time input, as "
               "<model>:<k>:<min>: pipeline k of <model> (`fold<k>`, in the "
               "order the pass reports them), built at its latency in the "
               "netlist (its most), takes the latency l in target cycles, "
               "from <min> to that many, on an input "
               "`latency_<model>_fold<k>`, held from before the target's "
               "reset. A folded pipeline is one copy of its logic on the "
               "host clock and a store of its results an instance, a slot "
               "an edge in flight: the latency is the slots the store "
               "takes in turn, so that a result is read l edges after its "
               "issue. The copy and the store are the netlist's; the "
               "simulator matches the design whose pipeline has l stages "
               "where the stages past its logic are delay alone. The least "
               "latency is checked against the frame: a result must land "
               "before its first read. A store of fold-store-ram's size is "
               "read ahead through a register as any (as far ahead as the "
               "least latency allows); none is kept in HBM">,
    ListOption<"runtimeChains", "runtime-chains", "std::string",
               "Reset shift chains whose depth is a run-time input, as "
               "<model>:<c>:<min>: chain group c of <model> (a valid bit and "
               "the tags beside it: register bits each taking the one "
               "before, keeping itself or taking a constant on the same "
               "controls, of the same depth; in the order "
               "foldsim-collapse-pipelines reports them), built at its depth "
               "in the netlist (its most), takes the depth d, from <min> to "
               "that many, on an input `latency_<model>_chain<c>`, held from "
               "before the target's reset. The chain keeps its elements and "
               "every read of element D - j reads element d - j instead: the "
               "first d elements of a chain are the chain d deep in every "
               "cycle, its reset's included. An element read that the least "
               "depth has not is refused. The valid chain gating a pipeline "
               "with runtime-latencies follows that one's latency without "
               "being named (its group: its depth less the pipeline's "
               "layers stays)">,
    ListOption<"runtimeInputs", "runtime-inputs", "std::string",
               "Model inputs fed by an input of the simulator, as "
               "<model>:<input>[=<port>][@<key>=<value>/...]: input <input> "
               "of <model>, which the netlist ties to one constant in every "
               "instance (a bound, a size: checked), is fed in every "
               "instance by the simulator's input <port> (`<model>_<input>` "
               "if not given) instead, held from before the target's reset. "
               "Without a list the port has the input's bits and is its "
               "value. With one, the port carries a key (a design "
               "parameter's value; the bits its largest key takes) and the "
               "input takes the value listed for it (decimal or 0x), from a "
               "register. A key that is none of the listed values gives "
               "no design built: while the port holds one, no frame starts, "
               "no output token leaves (an initial one neither) and the "
               "simulator's output `<port>_unlisted` is high (one "
               "a port that carries a key, last of the outputs). Inputs may "
               "share a port (the same keys, or the same bits). Such an "
               "input is static as a constant is -- it makes no output "
               "late, and is wired to the copy around the read registers -- "
               "but nothing is folded through it: an output that is a "
               "function of it stays a link, and an early output whose "
               "initial value is not the same at every listed value (or "
               "that reads an input of no list) is written late, in its own "
               "frame. The simulator then matches the design with the "
               "input tied to the value given. A model may carry its own "
               "entries (`foldsim.runtime_inputs`, as "
               "foldsim-generalize-sizes leaves them). Not with slr-groups">,
    Option<"runtimeEnable", "runtime-enable", "std::string", "",
           "FoldScout's run-time enable (foldsim-union-alternatives): the "
           "simulator's input (a runtime-inputs port of keys) that selects a "
           "value of the united design. Each instance is of the values its "
           "`foldscout.values` (and its containers') lists; at a value, the "
           "positions that evaluate only instances of other values are left "
           "out and those instances have no pass, the frame checked as a "
           "combination of runtime-counts is">,
    Option<"enableSchedule", "enable-schedule", "int64_t", "-1",
           "FOLDSCOUT_MULTISCHED (separate schedules for run-time enables, an "
           "extension of FoldScout): with runtime-enable, the simulator for "
           "one value of the enable, the key given, scheduled as that value "
           "alone needs: the instances of other values taken out (nothing "
           "the value reads is theirs), and each model's outputs late, and "
           "on which inputs, as the model with the enable's run-time input "
           "at that key computes them (the united model's other values' "
           "logic is still built: the copies stay the united design's). Only "
           "exact at that key; foldsim-union-schedules unites the values' "
           "simulators into one">,
    Option<"enableScheduleForward", "enable-schedule-forward", "bool", "true",
           "FOLDSCOUT_MULTISCHED, with enable-schedule: an instance's output "
           "that is one of its inputs at the value (a select between the "
           "values' drives) is read from that input's drive (false: through "
           "the instance)">,
    Option<"enableScheduleFrame", "enable-schedule-frame", "int64_t", "0",
           "FOLDSCOUT_MULTISCHED: with enable-schedule, the frame of the "
           "longest value: the position counter is as wide as its, so that "
           "the values' sequencers are one register in the united simulator "
           "(0: as wide as this value's frame needs)">,
    ListOption<"scheduleKeys", "schedule-keys", "std::string",
               "FOLDSCOUT_MULTISCHED, a schedule a group of a run-time port's "
               "keys, as <port>=<key>/<key>/...: the simulator for those keys "
               "of the port alone, scheduled as they need. A model's run-time "
               "inputs listed on the port that have one value over the keys "
               "are taken at it where each output's lateness is found (as "
               "enable-schedule takes the enable's at its key); a count "
               "listed on the port is at most the keys' counts, and the instances "
               "past the most of those counts (with what they hold), which "
               "nothing at those keys evaluates, stay in their copies and "
               "are laid out of the frame. Only exact at those keys; foldsim-union-schedules "
               "unites the groups' simulators, the group selected by the "
               "port's key (its `select`)">,
    ListOption<"copyStateGaps", "copy-state-gaps", "std::string",
               "FOLDSCOUT_MULTISCHED, with schedule-keys: <class>:<gap>, the "
               "least state gap of the class over every group's schedule: "
               "its copy is built for that gap (and without a ring), the "
               "same module in every group's simulator">,
    ListOption<"copyRings", "copy-rings", "std::string",
               "FOLDSCOUT_MULTISCHED, with copy-state-gaps: the classes whose "
               "copies keep their registers in a ring: those every group's "
               "schedule passes in a ring order (a schedule-only fold's "
               "report lists them, `copy rings:`)">,
    Option<"copyFrame", "copy-frame", "uint64_t", "0",
           "FOLDSCOUT_MULTISCHED, with schedule-keys: the shortest frame of "
           "any group's schedule, which a copy's folded stores are sized by">,
    ListOption<"runtimeCounts", "runtime-counts", "std::string",
               "Models whose instance count is a run-time input, as "
               "<model>:<min>: the simulator is built for the netlist's "
               "instances of <model> (its most) and takes the count n, from "
               "<min> to that many, on an input `count_<model>`, held from "
               "before the target's reset. It then simulates the netlist "
               "of the first n instances (in the order of their names, a run "
               "of digits as a number: a generate loop's index, whatever "
               "copies of the model hold them): an instance at or past n is "
               "never evaluated (no state, link or token of its moves), a "
               "reader outside the model of an instance at or past <min> "
               "reads the one as far from the last active instance (the "
               "last instance's reader reads instance n - 1, in the copy "
               "that holds it: a read of each copy's link and the count's "
               "choice), and the frame leaves out the positions that only "
               "evaluate instances past n, where every distance the "
               "schedule needs still holds (checked for every count; the "
               "report gives each count's frame). The schedule, its slot "
               "tables and every choice made from them are the full "
               "netlist's: the count moves the sequencer alone. As "
               "<model>+<model>...:<min>, models in lock step (a cell and a "
               "unit a lane: the same number of each): one count input, the "
               "first one's, and a read between their instances stays at "
               "its instance -- instance k of one reads instance k of the "
               "other at every count -- where a reader outside them reads "
               "the moving end. As "
               "<model>:<min>=<port>@<key>=<count>/... the count is not an "
               "input of its own: the simulator's input <port> carries a key "
               "(a design parameter's value) and the count is the one listed "
               "for it (the last listed for a key of none); run-time inputs "
               "listed on the same port (the same keys) follow the same "
               "value, so a count and the constants that follow it cannot "
               "disagree. Several "
               "models, each with its own count input: every combination of "
               "counts is checked (at most 4096, and at most 64 runs of "
               "positions left out at one). With `nest`, a model under a "
               "class of several instances is counted by its parent: the "
               "count is the children under each parent (the same number "
               "under all), count n keeps the first n children of every "
               "parent, and a reader outside the model reads child "
               "r - most + n of the same parent; a class under a counted "
               "one is kept with its parent, whether or not counted itself. "
               "With modulo (overlapped frames), a slot past the frame runs "
               "at its position of the next frame's, a frame of the count's "
               "length later, and the distances between frames are checked "
               "at each count too. With slot-segments, the position's "
               "counters and the slot-ahead registers step over a run of "
               "positions left out as the position does, loading the "
               "values of the position after it. "
               "Not with SLR groups, folded ports, "
               "virtual memories, staged-links, link-rings or "
               "csf-single-bank, nor copies with nested counts; a count's "
               "wiring that cannot be kept (an instance reading a later "
               "one, a constant of each instance read at a moving one, "
               "copies read at a moving instance by several instances of a "
               "model of several) is "
               "refused by name">,
    ListOption<"countReadFirst", "count-read-first", "std::string",
               "Counted models (runtime-counts, not nested, least count at "
               "least 2) whose last instance is read first: it is numbered "
               "second (after the first), so every count keeps it, and at a "
               "count n it stands for instance n - 1 -- its reads of the "
               "model's instances at or past the least count are taken from "
               "the last instance kept, as a reader outside the model takes "
               "them, and the others are instances 1 to n - 2. A reader of "
               "the last instance then reads one place at every count and "
               "the schedule may evaluate it first, as in the design built "
               "for n alone, with no instance more (the driver chooses the "
               "models by the design's shape: foldsim count_read_first)">,
    Option<"virtualMemories", "virtual-memories", "std::string", "\"\"",
           "A regex of target memory names (searched in the name and in "
           "<model>:<name>, as below; `auto`: none by name, every eligible "
           "memory by size, as vmem-auto-bits 1) -- "
           "<model>:<name>, the class's model, as the storage rules name "
           "it): each such registered-read memory "
           "of a folded class is kept outside the simulator (in HBM, behind "
           "the kernel's foldsim_vmem controller) instead of in a threaded "
           "RAM. A copy issues the memory's reads and writes as requests at "
           "its state pass and keeps each instance's read data from the "
           "responses; a slot whose instance's read has not been answered "
           "waits in a bubble, so the target's cycles never change">,
    Option<"vmemStagger", "vmem-stagger", "unsigned", "0",
           "With vmem-on-engines: the most positions a class virtual memory's "
           "requests may leave after its pass (held in registers, the valids "
           "stepped by the positions run), so that a copy's memories at one "
           "pass share engines at successive positions; bounded by the "
           "class's least gap between passes, the room (a controller's 32 "
           "entries) and the frame's end. Classes whose folded stores stream "
           "take part too (their folded stores keep their controllers). 0: "
           "every request at its pass">,
    Option<"vportEngines", "vport-engines", "bool", "false",
           "With page-engines: each page engine is a static port (the kernel's "
           "foldsim_vport, contract VB/STATUS 5.1): the simulator's vp<p>_* "
           "ports instead of an engine's vm<k>_* row interface and its "
           "controller. A request's address is its row's beat offset in the "
           "port's region ({member, instance, row} x the row's beats), its "
           "tag the engine's; a row of several 512-bit beats is answered beat "
           "by beat into a register of the row. Read after write by a fence "
           "class a member (vport-fence-shift), from the schedule's least "
           "distance from any write of the member to a later read; read-first "
           "members' writes wait for the reads before them (wr_pair)">,
    Option<"vportCopy", "vport-copy", "bool", "false",
           "With vport-engines and vmem-rings: a ring memory's image in its "
           "port's region (rows {image member, instance}), its reads copied "
           "into the image row by the port (rd_copy: answered with rsp_copied, "
           "no data), the ring's prefetches reads of the image at their "
           "positions on that port after every earlier copy (rd_after); no "
           "image controller, answer queue, table of reads in flight or "
           "prefetch queue. A ring's prefetch positions taken on its port">,
    Option<"vmemFoldEngines", "vmem-fold-on-engines", "bool", "false",
           "With vmem-on-engines: a folded store streamed to HBM "
           "(fold-store-stream) on a page engine too, at its requests' "
           "positions (each instance's issue: the landing ring's state pass, "
           "else its own), like any class virtual memory, instead of a "
           "controller of its own">,
    ListOption<"vmemSlrGroups", "vmem-slr-groups", "std::string",
           "With page-engines: <class>:<group> entries (the SLR each class's copy "
           "is placed in); a page engine carries the members of one group only "
           "(a link stream counts as its reader's), so that the engine's port, "
           "its member selects and its device-memory master sit in one SLR with "
           "the copies it serves and no member's row crosses an SLR boundary to "
           "reach it. Classes not named form a group of their own">,
    Option<"vportWriteBeats", "vport-write-beats", "bool", "false",
           "With vport-engines, vmem-on-engines, vmem-stagger and vport-hz: a "
           "target RAM's row wider than a beat written as its 512-bit beats at "
           "successive positions after its pass (beat k k positions after the "
           "first, its address the row's beat offset + k; a write-first "
           "member's read at its last beat), so its port's write rows are one "
           "beat; the row held in the simulator until its last beat (before "
           "the class's next pass). Reads stay whole rows. Not for copy rings">,
    Option<"vportShare", "vport-share", "unsigned", "0",
           "With vport-engines and vmem-on-engines: a target RAM (or copy "
           "ring) goes on the port, of those with its positions free and its "
           "beats within N percent of the port's R and W beats a frame, whose "
           "row grows least (a member wider than the port's rows widens it: "
           "cheaper than a new port), instead of the first port of rows at "
           "least as wide; 0: first fit">,
    Option<"vportHz", "vport-hz", "unsigned", "0",
           "With vport-engines: read after write by each port's table of "
           "write numbers by a hash of the row (2^N entries; the fences "
           "unused) instead of fence classes; 0: fence classes">,
    Option<"vportFenceShift", "vport-fence-shift", "unsigned", "4",
           "With vport-engines: the ports' fence sample interval's log2 (FS): "
           "a member whose writes precede its reads by at least (c + 1) x 2^FS "
           "positions reads in fence class c (at most 15); 0 waits for every "
           "earlier write's B">,
    Option<"snapshotMap", "snapshot-map", "std::string", "\"\"",
           "State snapshot (FOLDSIM_PROFILE): write where the simulator keeps "
           "the target's state to this JSON file -- each class's instances by "
           "thread (their paths in the design) and state passes, and each "
           "register and memory of its model with the store it becomes -- for "
           "foldsim_snapshot.py, which reads a held simulator's state as the "
           "design's. A report: the simulator is the same with it. Empty: none">,
    Option<"vmemReadyReads", "vmem-ready-reads", "bool", "false",
           "A virtual memory that no ready pass reads (its read data outside "
           "the cone of every output written at a ready pass, as the paged "
           "classes' readyRegisters find it) is waited for by the state pass "
           "alone, and its answer is needed by the next state pass, not the "
           "next ready pass: a class whose ready passes run early in the frame "
           "(late outputs) may keep such a memory in HBM within the round "
           "trip. A ready pass then reads that memory's stale read buffer, "
           "which reaches none of its outputs. The same values: no host cycle "
           "or target cycle moves where a read was answered anyway">,
    Option<"vmemMembersOut", "vmem-members-out", "std::string", "\"\"",
           "Report only: write every HBM member (each class virtual memory: a "
           "target memory, a state-row column, a page column or a folded store; "
           "each HBM link stream) as a member record (kind, class, copy, SLR "
           "group, widths, depth, instances, address form, state slots, "
           "landing and write slots, beats, lead, the copy's port indices, "
           "bits a frame, its engine today) to this JSON file: the input of a "
           "device-constant engine placement. Nothing in the netlist changes; "
           "empty: none">,
    Option<"portPlanOut", "port-plan-out", "std::string", "\"\"",
           "Report only: write every HBM member's request positions (each page "
           "engine member's reads and writes as placed; each class virtual "
           "memory's instances' state passes and folded-store issues, widths "
           "and kinds) to this JSON file, the input of a static-port placement "
           "model; empty: none">,
    Option<"vmemEngines", "vmem-on-engines", "bool", "false",
           "With page-engines: the class virtual memories (the target's RAMs; "
           "not page columns, rings or a class with folded-store streams) ride "
           "the page engines as members at their requests' own positions (each "
           "instance's state pass, a host cycle later for a held read), first "
           "fit on an engine of the same read-during-write order and row bytes "
           "whose positions are free, else a new one: a static port per engine, "
           "no controller and no member queue per memory. A copy's memories "
           "requesting at one position take distinct engines">,
    Option<"vmemCost", "vmem-cost", "bool", "false",
           "A memory the virtual-memory rules pick (pattern or size) stays a "
           "virtual memory only where that costs fewer LUTs than keeping its "
           "threaded image on chip in the copy: a member's select leaves (a "
           "third of a LUT a bit of its row, at the fit's level scale), its "
           "read ring (a row of LUTRAM per 32 entries) and its control, "
           "against the image in LUTRAM (instances x rows <= 64 entries a "
           "LUT6 column, 8 LUTs per 32 x 14 bits) or block RAM; the choices "
           "in the report">,
    Option<"vmemMergeLanes", "vmem-merge-lanes", "bool", "false",
           "With virtual-memories, the arrays a front end split from one "
           "target RAM (byte lanes, ways: the same depth, read-during-write "
           "order, read address and enable, and write address, registers "
           "that always agree counting as the same) are one virtual memory: "
           "a row of whole-byte lanes, each written under its own enable">,
    Option<"vmemAutoBits", "vmem-auto-bits", "uint64_t", "0",
           "Virtual memories by size (the constant shell): every registered-"
           "read target memory of a folded class with one read port and at "
           "most one write port whose threaded image (instances x rows x "
           "width) is at least N bits is a virtual memory, beside those "
           "virtual-memories names, whatever storage rule names it; a memory "
           "that cannot be one (read combinationally, more ports, too short a "
           "state gap) stays on chip and is counted in the report. 0: none by "
           "size">,
    Option<"vmemAutoInstanceBits", "vmem-auto-instance-bits", "uint64_t", "0",
           "As vmem-auto-bits, by the image of one instance (rows x width) "
           "at least N bits, not the threaded image: the same memories are "
           "virtual at every instance count, so the virtual memories (and "
           "their controllers) do not change with N (0: none)">,
    Option<"vmemRings", "vmem-rings", "unsigned", "0",
           "With virtual memories, each one's per-instance read buffer as a "
           "fixed ring (VmemRings.h): a read's answer is written to the "
           "instance's row of an image (a second virtual memory, a row per "
           "instance), read back N positions before the instance's next first "
           "use into entry instance mod R of a ring of R entries, R the "
           "smallest power of two the schedule's window allows. A class whose "
           "schedule leaves no room keeps its buffers (reported). 0: none">,
    Option<"foldStoreRings", "fold-store-rings", "unsigned", "0",
           "With fold-store-stream and without vmem-rings: the streamed folded "
           "stores' read buffers alone as vmem rings of this lead (VmemRings.h): "
           "a ring of R entries and a table of the reads in flight, the same at "
           "every instance count, in place of a read buffer row and a pending "
           "bit per instance; the class's other virtual memories keep theirs. "
           "With vmem-rings the stores take rings already. 0: none">,
    Option<"vmemRingImageEach", "vmem-ring-image-each", "bool", "false",
           "With vmem-rings: each ring its own image (a controller each); by "
           "default a class's rings share one image (a row per ring and "
           "instance, the ring in the requests' tag): one controller a class, "
           "as many at every instance count">,
    Option<"vmemRingEntries", "vmem-ring-entries", "unsigned", "1024",
           "With vmem-rings: the most entries a ring may take; a class that "
           "needs more keeps its buffers">,
    Option<"vmemRingClassControl", "vmem-ring-class-control", "bool", "false",
           "With vmem-rings: the rings of a class whose reads issue together "
           "(the copy's same instance output) share one table of reads in "
           "flight (an entry an issue, a bit per ring), one prefetch queue "
           "and one decision term each, in place of a table, a queue and "
           "terms per ring: a queued prefetch leaves once every one of its "
           "rings has read its instance's image row, each ring's read once "
           "no ring of the class has a read of the instance in flight. "
           "Exact as the rings are (a prefetch may only wait longer)">,
    Option<"vmemRingFlight", "vmem-ring-flight", "unsigned", "32",
           "With vmem-rings: the entries of each ring's table of reads in "
           "flight and of its answer-write queue (a power of two, at least "
           "8; default 32). 0: sized per ring by its read rate, the power of "
           "two covering the decision lead + 2 and the reads of an assumed "
           "256-position answer latency (prefetches a frame x 256 / II), "
           "between 8 and 32: a ring of a sparse class needs few. Never "
           "inexact: a ring whose table is full holds its decisions "
           "(bubbles)">,
    Option<"vmemSkipHeldReads", "vmem-skip-held-reads", "bool", "false",
           "With virtual-memories, a read whose address is provably the "
           "previous target cycle's (the address a function of mux(c, A, q) "
           "alone, q a register without reset whose next value is that mux: "
           "a registered read address with an enable, c low) is not issued "
           "when the row was not written since the instance's last read; the "
           "instance keeps its read data, which is that row's. Exact by "
           "construction; a bit per instance records whether its read data "
           "is current. Such a memory's requests leave a host cycle after the "
           "state pass, from registers (the skip decided there): its room is "
           "12 (10 with short-lead) and it needs a state gap of the lead + 2">,
    Option<"stagedEnv", "staged-env", "bool", "true",
           "The environment's endpoints take a token a host cycle after it "
           "is offered (registered token ends), not in that host cycle">,
    Option<"announcedEnv", "announced-env", "bool", "false",
           "Each input channel of the netlist has a `<name>_soon` beside its "
           "valid: high in a host cycle when the environment's endpoint "
           "offers the channel's next token (one it has not offered yet) in "
           "the host cycle after, and keeps it offered until it is taken. "
           "The frame's start counts an announced token as one offered now "
           "(it is taken before the frame's load), so the environment's "
           "round trip is a host cycle shorter: an endpoint announces its "
           "next tokens in the host cycle it finishes its cycle. Exact for "
           "any endpoint: `_soon` low is always allowed (the frame then "
           "waits for the valid). Refused with fold-ports' response records "
           "and with slr-group-env">,
    Option<"zeroLatencyChains", "zero-latency-chains", "bool", "false",
           "With zero-latency-links, every late link too, also where its "
           "reader's input reaches an output combinationally: links then "
           "chain across classes within a host cycle, as the native design "
           "evaluates them within a cycle (Beacon checks the depth "
           "against the native netlist's)">,
    Option<"zeroLatencyLinks", "zero-latency-links", "bool", "false",
           "A late link a reader takes in its producer's own host cycle, "
           "around its read register, where the reader's input reaches no "
           "output combinationally and the logic estimated on both sides "
           "stays shallow">,
    Option<"modulo", "modulo", "bool", "false",
           "Overlap consecutive frames' evaluations: a slot past the frame "
           "runs in the next frame's, so the frame is bounded by each copy's "
           "evaluations and the dependences across frames, not by the "
           "longest chain within one">,
    Option<"slrGroups", "slr-groups", "unsigned", "0",
           "Place the classes (each copy its own) in at most this many SLR "
           "groups, each kept whole in one SLR: the assignment within "
           "slr-capacity with the shortest frame, then the fewest link bits "
           "between groups. A link between groups is taken a host cycle "
           "later, registered at its producer's group and read into its "
           "consumer's, never in its producer's host cycle; each group's "
           "logic, copies and links read into it is a module instance "
           "`foldsim_slr<g>` of the simulator. 0: no groups">,
    ListOption<"slrSites", "slr-sites", "std::string",
               "With slr-groups, each class's LUT sites, as <class>:<sites> "
               "(a class not listed takes none); with sll-estimate also "
               "<class>:<sites>/<r1>/...: further resources (flops, URAM, "
               "block RAM...) each kept within its SLR's (slr-capacities)">,
    Option<"slrCapacity", "slr-capacity", "uint64_t", "0",
           "With slr-groups, the most LUT sites of a group (0: any)">,
    ListOption<"slrCapacities", "slr-capacities", "std::string",
               "With slr-groups, each group's most LUT sites, one per group: "
               "group g is the region's g-th SLR (the floorplan names it), so "
               "unequal SLRs each take what fits them; replaces slr-capacity; "
               "<sites>/<r1>/... gives sll-estimate the further resources' "
               "capacities (the same number for every group)">,
    Option<"sllEstimate", "sll-estimate", "bool", "false",
           "Report the SLLs the design needs at the least: of the assignments "
           "of the classes to the region's SLRs (slr-capacities, in order, "
           "and slr-sites), the smallest worst boundary of link bits; a class "
           "larger than every SLR is named (its own cut is not known); and "
           "the wires between each pair of classes">,
    Option<"slrSllBudget", "slr-sll-budget", "uint64_t", "0",
           "With slr-groups and slr-capacities, the most bits an assignment "
           "may put over any one SLR boundary (its SLLs; 0: any), as the SLL "
           "model counts the build's group ports: the links' crossing "
           "registers (serialized, per reading group), the producers' "
           "controls, the environment, the virtual memories' controllers and "
           "the HBM link streams' engines (the level in slr-level-group)">,
    Option<"slrAdjacent", "slr-adjacent", "bool", "false",
           "With slr-groups and slr-capacities (group g on the region's g-th "
           "SLR): no link between groups more than one SLR apart. Such a link "
           "crosses an SLR it does not use on that SLR's own routing and SLLs "
           "(g16i1p1e: the 1,334 bits between SLR0 and SLR2 were 9-18 % of the "
           "wirelength over SLR1's congested windows); the assignment search "
           "prunes it">,
    Option<"slrGroupVmem", "slr-group-vmem", "bool", "false",
           "With slr-groups and virtual memories: each virtual memory's ring "
           "(its read buffer, the answers' landing and their control) built in "
           "its class's SLR group, as slr-link-rams for links; the memory's "
           "ports cross to that group">,
    Option<"linkReaderRamReport", "link-reader-ram-report", "bool", "false",
           "Report the links as reader-indexed RAMs would take them (an entry "
           "per reader instance, written at each producer's write slot): the "
           "pieces, those with two writes or more in one host cycle, and those "
           "whose writes, taken one a host cycle in slot order, would land "
           "after their reads (the II would grow, or the RAM be banked). "
           "Report only">,
    Option<"slrSearchNodes", "slr-search-nodes", "uint64_t", "20000000",
           "With slr-groups: the branch and bound's node limit">,
    Option<"slrRepair", "slr-repair", "bool", "true",
           "With slr-groups: before the branch and bound, a greedy assignment "
           "(each class, largest first, to the group it leaves least full) "
           "repaired by moving one class or swapping two between groups while "
           "that lowers the overflow of the groups' caps and the boundaries' "
           "budgets; kept if it fits them all (the search then looks for "
           "better ones). Without it, groups full to within a few sites can "
           "outlast the search's node limit">,
    Option<"slrVmemPortsLocal", "slr-vmem-ports-local", "bool", "false",
           "With slr-groups: the virtual memories' kernel controllers sit in "
           "their memories' SLR groups (foldsim --vmem-engines local, "
           "--vmem-group slr: the flow pins them there), so a vm<k>_ port's net "
           "is its group's, not the level's (the built boundaries, "
           "slr-sll-export)">,
    Option<"slrChargeLinks", "slr-charge-links", "bool", "false",
           "With slr-groups: each class also carries into its group the "
           "on-chip storage of the links it reads (built in the reader's "
           "group: width x producer entries, in the RAM link-ultra-depth / "
           "link-block-depth give its depth, else distributed RAM in LUTs, "
           "also LUT sites) and its resident state RAMs (state-in-ram), in "
           "the slr-resources kinds, so a group is judged with all of it">,
    Option<"slrResources", "slr-resources", "std::string", "\"uram10,bram10\"",
           "With slr-groups: the kinds of the further resources of "
           "slr-capacities and slr-sites, in order: uram10 / bram10 (tenths "
           "of a URAM288 / RAMB36), lutram (LUTs of distributed RAM); others "
           "are carried but not charged">,
    Option<"slrSitesPerLut", "slr-sites-per-lut", "unsigned", "1455",
           "With slr-charge-links: LUT sites a LUT, in thousandths (the "
           "region's sites_per_lut)">,
    Option<"slrLevelReserve", "slr-level-reserve", "std::string", "\"\"",
           "With slr-groups and slr-level-group: the level's own logic and "
           "RAM (sites[/<resource>...]), taken from that group's capacity "
           "before an assignment is chosen">,
    Option<"slrGlueMeasured", "slr-glue-measured", "std::string", "\"\"",
           "With slr-groups: a JSON file of an earlier build's SLR group "
           "modules' own logic per class (foldsim_slr_glue.py: link selects, "
           "serializers, sequencers, crossing registers, rings; placed LUTs "
           "and LUTRAM), each class charged its own in its group (LUT sites, "
           "and distributed RAM with slr-resources' lutram); a class it does "
           "not name is charged nothing">,
    Option<"slrVmemCharge", "slr-vmem-charge", "std::string", "\"\"",
           "With slr-groups: what each virtual memory takes in its class's "
           "group (its ring or read buffer and request glue with "
           "slr-group-vmem; sites[/<resource>...]), per memory the fold will "
           "make virtual (virtual-memories, vmem-auto-bits), counted before "
           "the virtual memories are built">,
    Option<"slrLevelGroup", "slr-level-group", "int", "-1",
           "With slr-groups: the group the simulator level and the "
           "environment sit with (the driver's --slr-level): the SLL model's "
           "bits between a class and the level (its environment channels, its "
           "memories' controllers, its controls) cross the boundaries to that "
           "group; with slr-adjacent a class with netlist port bits is kept "
           "within one SLR of it (and they rank its cut). -1: unknown (the "
           "level's bits not counted)">,
    ListOption<"slrSerialize", "slr-serialize", "std::string",
               "With slr-groups, the links between groups of the given classes "
               "(globs; a copy goes by its class's name) carried over k host "
               "cycles on a k-th of the wires (super long lines), as "
               "<glob>:<k>, or <k> for every class (a later entry wins): the "
               "producer's group holds the bits its pass writes and sends a "
               "k-th of them a host cycle from the held bits (the crossing "
               "register fed by registers alone), the reader's group shifts "
               "them back together and writes the link k + 1 host cycles after "
               "the pass (1 unserialized), so its reader takes it k + 1 host "
               "cycles later. The "
               "class's passes of each kind (its state pass, its ready passes "
               "of a level) are kept k apart; SLL budgets and cuts count a "
               "k-th of its bits. auto or auto:<kmax> (default 8): each class "
               "the largest k <= kmax whose passes, k apart, fit the ungrouped "
               "schedule's modulo lower bound (k x instances <= it); an entry "
               "after `auto` keeps its k for the classes it names">,
    ListOption<"slrAssign", "slr-assign", "std::string",
               "With slr-groups, classes pinned to a group, as "
               "<class>:<group>">,
    Option<"readyLevels", "ready-levels", "std::string", "\"auto\"",
           "Ready passes split by level: a model's ready outputs written in "
           "as many ready passes as keep the frame acyclic, each pass once "
           "the inputs its outputs depend on are written. `auto` splits them "
           "only where one ready pass per model leaves every choice of ready "
           "passes with a cycle; `off` never; `always` for every choice; "
           "`rank` for every choice, a pass per rank of a model's outputs, "
           "never merged (a test of the split passes)">,
    Option<"registerStateEntries", "register-state-entries", "unsigned", "2",
           "Per-instance state (registers and memory read buffers) of at most "
           "this many instances is kept in flops, not distributed RAM: a "
           "shallow distributed RAM spends a LUT's whole depth on a few words, "
           "and a two-word read folds into the bypass LUT; 0 keeps every "
           "store in distributed RAM">,
    ListOption<"storage", "storage", "std::string",
               "The storage of folded state stores, as <model>:<store>=<kind>, "
               "<kind> a Vivado ram_style (registers, distributed, block, "
               "ultra). <store> is a memory of the model, by name, or `regs` "
               "or `regs>=<width>`: the per-instance stores of its registers, "
               "those at least <width> bits wide (the largest such bound "
               "applies). A copy of <model> takes its rules. A register store "
               "in block or ultra RAM is read a host cycle early, registered, "
               "which needs a state gap of 4. Without rules the stores keep "
               "the default rules">,
    Option<"forwardAfterLevels", "forward-after-levels", "unsigned", "8",
           "A link read the schedule forwards a write to in its host cycle "
           "is forwarded past the reader's read register, from a register of "
           "the written bits, where the reader's input reaches no output and "
           "its logic behind the register stays below this many levels with "
           "the choice: the producer's path then ends at that register, not "
           "through the choice into the read register; 0 forwards every one "
           "into the read register">,
    ListOption<"page", "page", "std::string",
               "Paged register state, as <model>:<p> (or *:<p> for every "
               "model): a copy of the model of several instances keeps its "
               "registers in one page RAM per region (block RAM, or the "
               "<model>:pages=<kind> storage rule) and moves an instance's "
               "state in and out p host cycles at a time: its pages are read "
               "into a fetch buffer over the p slots before its state pass, "
               "and its next state written back from a write-back buffer over "
               "the p host cycles after. The evaluation stays one host cycle; "
               "the copy's state passes are p slots apart and the frame at "
               "least p + 4. Registers a ready pass reads keep their stores">,
    Option<"pageHbmColumnBits", "page-hbm-column-bits", "unsigned", "4096",
           "With a model's pages off chip (storage <model>:pages=hbm): the "
           "most bits of a page word in one virtual memory's row (a multiple "
           "of 8); each such column is a virtual memory of its own, served by "
           "a controller of its own">,
    Option<"pageEngines", "page-engines", "unsigned", "0",
           "With a model's pages off chip: its page columns carried by "
           "shared engines (HBM page streams), at most this many, instead of "
           "a controller per column. An engine is one virtual memory of one "
           "image (INSTANCES 1) whose rows are {member, instance, page}; its "
           "requests are tagged by member and instance (foldsim_vmem TAGW), "
           "and the columns it carries never request at the same position "
           "(the frame's static order, checked): no member FIFO, no "
           "arbitration. Columns of one copy move together, so a copy's "
           "columns need engines of their own; copies whose page traffic "
           "falls in other positions share them. 0: a controller per column">,
    Option<"pageHbmWindow", "page-hbm-window", "unsigned", "0",
           "With a model's pages off chip: an on-chip window of at most this "
           "many instances' pages per copy, filled from the virtual memories "
           "that many instances ahead of their state passes (each instance's "
           "pages prefetched at the copy's state pass that many before), so "
           "the round trip hides behind them; the fetch buffer loads from it "
           "as from an on-chip page RAM. The compiler takes the most slots "
           "the schedule allows (a divisor of the copy's instances). 0: no "
           "window, each fetch from the copy's state pass before">,
    Option<"pageMemoryBits", "page-memory-bits", "unsigned", "4096",
           "With page: a memory read combinationally (a queue, a register "
           "file, a predictor table) of at most this many bits, which no "
           "ready pass reads, pages with its instance's registers: each row "
           "a register, its reads a choice of the rows from the fetch buffer, "
           "its writes the rows' next values (0: registers only)">,
    Option<"pageMemories", "page-memories", "std::string", "\"\"",
           "With page-memory-bits: a regex of the memories that page as rows "
           "(empty: every one that qualifies)">,
    Option<"pageRows", "page-rows", "std::string", "\"\"",
           "With page: a regex of <model>:<memory> names that page as rows "
           "whatever their size (a cost model's choice, foldsim --state "
           "auto), besides those page-memory-bits and page-memories take; "
           "the other conditions of a row memory hold">,
    Option<"pageMasks", "page-masks", "bool", "true",
           "With page: a paged register written under an enable keeps it, "
           "registered at the state pass, as its bytes' write mask in the "
           "page RAM (block RAM's 9-bit bytes, ultra RAM's 8-bit), its next "
           "value written straight into its write-back register; registers "
           "of one enable share bytes, each enable's padded to whole bytes. "
           "Off, the page is dense and such a register writes its old value "
           "where its enable is low, through a mux after the target logic">,
    Option<"shareLinkWrites", "share-link-writes", "bool", "true",
           "A producer's bits read by several classes' inputs are registered "
           "once and written to each reader's link a host cycle after the "
           "pass, forwarded from the register to a read in between: the "
           "producer's path ends at that one register, not at every reader's "
           "link">,
    Option<"zeroChainLevels", "zero-chain-levels", "unsigned", "0",
           "With zero-latency-chains: the most estimated logic levels a chain "
           "of links taken in their producers' host cycle may reach into a "
           "reader's state (each class's levels before its outputs and after "
           "its inputs, each link's choice of source 3 more, instance by "
           "instance); the first link of a chain past it is taken a host "
           "cycle later from its register. 0: no bound (zero-chain-hops "
           "alone)">,
    Option<"zeroChainHops", "zero-chain-hops", "unsigned", "0",
           "With zero-latency-chains: the most links taken in their "
           "producers' host cycle a combinational path may cross, instance "
           "by instance (each adds its reader's choice of source to the "
           "path); a link that would pass them is taken a host cycle later "
           "from its register, where the chain starts anew. 0: no bound">,
    Option<"compactLinks", "compact-links", "bool", "false",
           "A link whose reader takes fewer of its producer's instances than "
           "the producer has (a per-lane port read by its own lane's "
           "instances, say) keeps only those: an entry per instance read, "
           "written at the producer's instance's entry by a table of the "
           "slot's instance, the other instances' writes masked. The schedule "
           "report gives every link's storage, compact or not">,
    Option<"linkBlockDepth", "link-block-depth", "unsigned", "0",
           "A link memory at least this deep (entries x banks) that is the "
           "only source of its reader's bits and never forwarded or taken in "
           "its producer's host cycle is a block RAM, read at the same "
           "registered address a host cycle on into its output register, "
           "which is the read register (0: none)">,
    Option<"linkUltraDepth", "link-ultra-depth", "unsigned", "0",
           "As link-block-depth, in ultra RAM (0: none)">,
    Option<"linkKindCost", "link-kind-cost", "bool", "false",
           "Each link memory that may be block or ultra RAM (read through its "
           "output register) takes the kind (block RAM, ultra RAM, distributed "
           "RAM) by primitive cost against the remaining device budget per "
           "kind, instead of the link-block-depth / link-ultra-depth "
           "thresholds: largest first, the kind that leaves the highest "
           "utilization of the three (URAM288, RAMB36, LUTs) lowest. link-kinds "
           "rules still win. Reported as `link-kind-cost:`">,
    Option<"linkKindDevice", "link-kind-device", "std::string",
           "\"1029,2052,1307904\"",
           "With link-kind-cost: the device's URAM288, RAMB36 and LUTs at the "
           "fill target, \"<uram>,<ramb36>,<luts>\" (default: the V80 "
           "region's at 0.85)">,
    Option<"linkKindGroups", "link-kind-groups", "std::string", "\"\"",
           "With link-kind-cost and SLR groups: each group's budget, "
           "\"<uram>,<ramb36>,<luts>;...\" (group g the region's g-th SLR); a "
           "link's memory is in its reader's group and priced against it. "
           "Empty: the device's (link-kind-device)">,
    Option<"linkKindGroupOthers", "link-kind-group-others", "std::string", "\"\"",
           "With link-kind-groups: what the rest takes of each group's, "
           "\"<uram>,<ramb36>,<luts>;...\" (missing groups: none)">,
    Option<"slrKept", "slr-kept", "unsigned", "8",
           "With slr-groups: the assignments with the fewest bits between "
           "groups kept and each scheduled (a line each), the shortest frame "
           "chosen; the first whose frame is the modulo search's lower bound "
           "is chosen at once (none can beat it). Each is a whole schedule: at "
           "32 SMs tens of seconds">,
    Option<"slrCrossSelectNoDeeper", "slr-cross-select-no-deeper", "bool", "false",
           "With slr-cross-select: a select is registered a host cycle ahead "
           "only where its lead (its logic over its registers' next values) "
           "is no deeper than the select itself (logic levels estimated: an "
           "adder or order compare two, a table read by its index bits, "
           "wiring none); else it stays as it is (a sequencer's next value "
           "puts the position's increment before the select's decoder: "
           "12-14 levels on a 16-SM fold where the select has 10-11)">,
    Option<"slrSerialReceive", "slr-serial-receive", "bool", "false",
           "With slr-serialize: the reader's side of a serialized link "
           "takes each chunk into a register in the reader's group before "
           "its shift registers and the reader's logic read it, so the "
           "chunk register's route across the SLRs ends at one load, not at "
           "every reader of the link's bits (a socket's response link: "
           "1,076 loads in another SLR); the link one host cycle longer "
           "(its cross latency k + hops + 1), every chunk alike">,
    Option<"slrHopRegisters", "slr-hop-registers", "bool", "false",
           "With SLR groups in die order (as --slr-region lists the SLRs): a "
           "link between groups k > 1 apart is registered once per SLR "
           "boundary, its bits in a register in each group between, k host "
           "cycles (its write's enable, entry and bank as many later), rather "
           "than in one register whose route crosses k boundaries; an "
           "slr-serialize class's chunk register is followed by one in each "
           "group between (its links k - 1 host cycles later)">,
    Option<"slrSllExport", "slr-sll-export", "std::string", "\"\"",
           "With slr-groups: after the build, a JSON file of the group ports "
           "between the level and the groups, each by the classes whose ops "
           "use it (their domains), for slr-sll-measured">,
    ListOption<"slrSllMeasured", "slr-sll-measured", "std::string",
               "With slr-groups: slr-sll-export files of earlier builds of the "
               "design: their measured ports between the level and the classes "
               "that the SLL model has no items for (the virtual memories' "
               "ports, read rings, environment frames) join the model, each to "
               "its classes' groups (a later file wins for the classes it "
               "measured: every class in a group there)">,
    Option<"slrGroupPorts", "slr-group-ports", "bool", "false",
           "With SLR groups and fold-ports: the folded port bundles' outputs "
           "(their link reads and queues) and the request records' memories "
           "and selection built in the group of the bundles' producers, so "
           "only the folded record leaves the group, not every bundle (the "
           "same logic, in the producers' group; an error if the bundles' "
           "producers are in more than one group)">,
    Option<"slrCrossSelect", "slr-cross-select", "bool", "false",
           "With SLR groups: a register whose next value is a select of data "
           "another partition drives (a link read forwarding the crossing "
           "write) takes the select from a register of its own, loaded with "
           "the select's logic over its registers' next values (only "
           "registers without reset or preset, undefined until written): the "
           "crossing data meets the register through the select's LUT alone. "
           "The same value in every host cycle after the first">,
    Option<"portsRoomAhead", "ports-room-ahead", "bool", "false",
           "Each output's room term of the frame's start (go) a register of "
           "the host cycle before: R(t) = [S(t-1) + 1 < capacity] with S the "
           "queue's count plus its frames decided and not pushed (count alone "
           "without modulo frames); S grows by at most one a host cycle and "
           "the room the start needs is at most S, so R implies it: the same "
           "tokens in the same target cycles, a frame waiting a host cycle "
           "longer only while a queue is within one entry of full. The term "
           "(and its go partial, go-partials) then reads registers, not the "
           "host cycle's push and pop logic (a folded port's lowest-sendable "
           "record select: 13 levels at 16 SMs)">,
    Option<"slrGroupOutputs", "slr-group-outputs", "bool", "false",
           "With SLR groups: an output of the simulator (not a folded port) "
           "whose pieces one group's classes produce is built in that group, "
           "as slr-group-ports builds a folded one: its link reads, its "
           "queue, dues and room term, so the producers' outputs meet logic "
           "inside their own SLR and the output leaves the group from its "
           "queue (and, with slr-env-home, its buffer's registers). The same "
           "logic, in the producers' group: no value or host cycle moves">,
    Option<"slrLinkRams", "slr-link-rams", "bool", "false",
           "With SLR groups: links may be block or ultra RAM too (by "
           "link-block-depth / link-ultra-depth or link-kind-cost), the memory "
           "in its reader's group, as without groups; a link read a host cycle "
           "ahead between groups, whose write lands a host cycle later, only "
           "where no write lands in the three host cycles before its read "
           "(false: every link with groups distributed RAM or registers)">,
    Option<"slrGroupControl", "slr-group-control", "bool", "false",
           "With SLR groups: each class's controls built in its class's "
           "group, not in the simulator level: its sequencer (and, nested, "
           "the next position it loads from its parent's), bubble register, "
           "slot tables and their register chains. Only the frame decision "
           "(go, advance) and the parent's sequencer cross into a group. The "
           "same netlist apart from the hierarchy: no value or host cycle "
           "moves">,
    Option<"slrGroupLocal", "slr-group-local", "unsigned", "0",
           "With SLR groups: each group computes the simulator level's "
           "combinational values it reads (the frame decision's go and "
           "advance, a frame input's select) itself, from their registers: "
           "the level's logic cone of such a value, up to this many ops, is "
           "cloned into the group, so that every value entering a group "
           "leaves a register (no logic before an SLR crossing). The same "
           "values in the same host cycles. 0: off">,
    Option<"slrGroupOwn", "slr-group-own", "unsigned", "0",
           "With SLR groups: each group owns the simulator level's control "
           "it reads: a level register a group reads, directly or through the "
           "level's logic, is replicated into the group with its next-value "
           "cone, back through the registers that cone reads, up to this many "
           "ops a closure (ports, memories, instances and other groups' "
           "values end it). Replicas hold their originals' values in every "
           "host cycle: nothing moves. No level register then fans out over "
           "the groups. 0: off">,
    Option<"slrGroupCut", "slr-group-cut", "bool", "false",
           "With slr-group-own and slr-group-reset: a value a group reads whose "
           "closure is past slr-group-own's limit (the frame sequencer's, which "
           "reads every memory port's tokens) is not left in the level: the "
           "level computes it two host cycles ahead (its next-value logic "
           "applied twice: registers by their next values, logic over them), "
           "registers that, and each reading group registers it again. One "
           "cone in the level, every crossing registered at both ends, the "
           "same value in every host cycle. A value whose lead reaches a "
           "port, an instance output or a memory read within two register "
           "stages stays in the level (reported)">,
    Option<"uramCascadeMax", "uram-cascade-max", "unsigned", "8",
           "The highest URAM288 cascade an ultra RAM states (cascade_height): "
           "a deeper memory is built of several chains at most this high. A "
           "cascade is one vertical run of a URAM column's sites: on the V80 "
           "a chain of 32 found no legal place in SLR0 and crosses clock-region "
           "row breaks anywhere; chains of 8 place">,
    Option<"slrGroupHome", "slr-group-home", "bool", "false",
           "With slr-group-own: a level register whose next value reads, "
           "through the level's logic, more outputs of one group's instances "
           "than of all the others together (a virtual memory's pending bit "
           "read ahead: its copy's issue and pending outputs) is homed in that group -- moved there "
           "with its next-value cone, not replicated -- and every other "
           "group and the level read the home's register. Its cone's "
           "instance outputs then stay in their SLR; what crosses is a "
           "register. The same values in every host cycle: nothing moves">,
    Option<"slrGroupEnv", "slr-group-env", "bool", "false",
           "With SLR groups: each environment channel (P_valid / P_<data> / "
           "P_ready) enters through one register stage in the level and one "
           "per group (replicated with slr-group-own), behind a one-token "
           "elastic buffer (credit in, present-and-confirm out), and the "
           "reset through one level register: no input port loads more than "
           "one SLR. The same tokens in the same order; host cycles move. "
           "FoldScout's run-time parameters (a count, a latency, a chain's "
           "depth, a runtime-input's port) enter through the same two "
           "stages, of no reset: the input is held from before the "
           "target's reset, and the simulator's reset four host cycles or "
           "more">,
    Option<"slrEnvInHome", "slr-env-in-home", "bool", "false",
           "With slr-group-env and slr-group-own: an environment input's "
           "first stage register whose every reader is one group's (the "
           "second stages slr-group-own replicated into it) is that group's "
           "too, not the level's: the port loads that group's SLR alone (one "
           "SLR, as before), and a channel from a kernel end beside that SLR "
           "(the folded memory endpoint, --mem-endpoint-slr) no longer "
           "detours through the level's SLR. The same registers, the same "
           "values in every host cycle">,
    Option<"slrEnvValidReg", "slr-env-valid-reg", "bool", "false",
           "With slr-group-env: an output channel's presented valid is a "
           "register of its own (its next the buffer's valid function a "
           "host cycle ahead, the reset taken a host cycle earlier), not a "
           "LUT over the buffer's registers: the channel leaves its group "
           "(slr-env-home) from registers alone. The same valid in every "
           "host cycle but a reset's first">,
    Option<"slrEnvHome", "slr-env-home", "bool", "false",
           "With slr-group-env: an output channel whose valid and data one "
           "group computes (a folded port record built in its producers' "
           "group, with slr-group-ports) gets its elastic buffer (the data "
           "registers, full and shown) in that group, beside what fills it: "
           "the channel leaves the group from registers, and only the stage "
           "registers' handshake crosses back. The same netlist apart from "
           "the hierarchy: no value or host cycle moves">,
    Option<"slrCrossCofactor", "slr-cross-cofactor", "unsigned", "0",
           "With SLR groups: a register's next value (and clock enable) that "
           "reads, through its partition's logic (a group's, or the "
           "level's), at most this many one-bit values another partition "
           "drives (the frame decision's partials, replicated at their "
           "source) is expanded over them: a select by those bits of the "
           "logic's cofactors with them constant, folded after. Each such bit "
           "then meets the register through the select alone -- one LUT for "
           "two bits, or three where the cofactors fold (a held register's) "
           "-- not through the AND and the muxes after it. The same function: "
           "no value or host cycle moves. 0: off">,
    Option<"slrCrossCofactorOutputs", "slr-cross-cofactor-outputs", "bool", "false",
           "With slr-cross-cofactor: the frame decision's partials (advance-"
           "and go-partials) also take as late bits the one-bit outputs of "
           "the instances in their partition (the copies' virtual-memory "
           "issues, say: their logic runs inside the copy before the "
           "partial's AND and selects), the deepest first by the logic "
           "depth of the instance's module, as many as the bound leaves "
           "after the bits another partition drives. The same function: no "
           "value or host cycle moves">,
    Option<"physicalDomains", "physical-domains", "bool", "false",
           "Physical domains: the simulator emitted as a tree of modules "
           "that mirrors the class tree. Class c's domain `<sim>_dom_<c>` "
           "(instance `fs_dom_<c>`) holds its copies, its controls (its "
           "sequencer, slot tables, register chains), the links read into it "
           "and the domains of its child classes; a class whose parent is in "
           "another module (another SLR group, with slr-groups) is a domain "
           "root there. What crosses a domain boundary is reported (bits, and "
           "those not from a register or memory read). Every domain is a "
           "placement unit (a pblock, an SLR assignment). The same netlist "
           "apart from the hierarchy: no value or host cycle moves">,
    ListOption<"domainMerge", "domain-merge", "std::string",
               "With physical-domains: the classes (<class>[:<LUTs>], the "
               "driver's per-copy LUT price, from --domain-merge-lut) that get "
               "no domain of their own: a merged class's copies, controls, "
               "incoming links and memories are emitted in its nearest domain "
               "ancestor's module (or the group's own logic), and its child "
               "classes' domains nest there. The domain report names each "
               "merged class and its host. The same netlist apart from the "
               "hierarchy">,
    Option<"slrGroupReset", "slr-group-reset", "bool", "false",
           "With SLR groups: the simulator's reset registered once in each "
           "group (inside the group's module) and once for the level, so that "
           "no reset wire spans the device: the whole simulator leaves reset "
           "one host cycle after hostReset falls, uniformly (no value moves; "
           "one host cycle more after reset). The simulator's ready and valid "
           "outputs are held low in that host cycle">,
    Option<"linkKindOthers", "link-kind-others", "std::string", "\"0,0,0\"",
           "With link-kind-cost: what the rest of the simulator takes of each "
           "(\"<uram>,<ramb36>,<luts>\": URAM288, RAMB36, logic and other "
           "LUTRAM LUTs), as a first fold built it "
           "(foldsim_link_kinds.py); 0,0,0: links alone">,
    Option<"hbmRoundTrip", "hbm-round-trip", "unsigned", "0",
           "The HBM round trip every off-chip read must be issued ahead of "
           "its use, in host cycles (the card's loaded latency and a margin; "
           "0: the built-in leads, 64 for streamed state rows, 48 / 112 for "
           "link and mailbox streams). Streamed state rows prefetch at least "
           "this far ahead of their first pass (a landing window of as many "
           "slots as the spacing of the streamed instances needs: constant "
           "in the instance count, since both the streamed instances and the "
           "frame grow with it); link and mailbox streams request their rows "
           "this far ahead plus the decision lead and a margin, where the "
           "schedule's room allows; a link whose room is shorter stays on "
           "chip (it is read the same frame it is written); vmem and "
           "fold-store rings re-read their answers this far ahead, their "
           "tables of reads in flight sized by each ring's read rate times "
           "it (vmem-ring-flight unset)">,
    Option<"linkHbmLead", "link-hbm-lead", "unsigned", "48",
           "HBM link streams (link-kinds kind hbm): the most positions a "
           "row's request precedes its landing (the memory's round trip in "
           "host cycles and a margin; less where a stream's writes come "
           "later)">,
    Option<"pageEnginesPP", "page-engines-pp", "bool", "false",
           "With page-engines and state-in-ram-pp's streamed rows: a PP class's "
           "row chunks ride the page engines (members at their own read and "
           "write positions) instead of a controller each">,
    Option<"ppBeatBits", "pp-beat-bits", "unsigned", "0",
           "With page-engines-pp: a streamed PP class's rows move as beats of "
           "at most this many bits (whole 72-bit columns, a power of two "
           "beats a row): the prefetch reads beat by beat, each pass's row "
           "into a buffer of the class's rows, drained a beat a position "
           "after its last row's pass; the class's reads and drains move by "
           "a constant each to share an engine. One member a class (no "
           "chunks of 56 columns). 0: whole rows">,
    Option<"ppChunkColumns", "pp-chunk-columns", "unsigned", "56",
           "A streamed PP class's row chunks (a virtual memory each): at most "
           "this many 72-bit columns a chunk (56: 4,032 bits, a row of 8 "
           "beats; 7: 504 bits, a beat, so that every chunk is one page-engine "
           "lane and a row's chunks stripe over engines at the same positions)">,
    Option<"streamMasters", "stream-masters", "unsigned", "8",
           "The kernel's device-memory masters the HBM state streams spread "
           "over (K: 8 vNoC MEM ports; up to 64 direct HBM ports on asl9): "
           "the bandwidth model's master count and the most chunks a streamed "
           "PP class spreads over">,
    Option<"streamMasterBits", "stream-master-bits", "unsigned", "1024",
           "Usable HBM bits a host cycle of one such master, read and write "
           "together (1,024: 8 masters x 10,240 b/hc at 0.8; a direct port: "
           "160 at its 2,000 + 2,000 MB/s reservation, 1,024 raw at 200 MHz)">,
    Option<"streamMoveBits", "stream-move-bits", "unsigned", "32",
           "The fewest bits one row transfer moves on a master (its beat: "
           "256 for a 256-bit direct port), for the bandwidth model">,
    Option<"ppDirtyWriteback", "pp-dirty-writeback", "bool", "false",
           "state-in-ram-pp rows streamed from HBM: a pass writes only the "
           "bytes of its row that changed (its new row against the row it "
           "read, the window's copy of HBM's), and no write where none did: "
           "HBM keeps the equal bytes it holds">,
    Option<"ppIdleSkip", "pp-idle-skip", "bool", "false",
           "With pp-dirty-writeback: a streamed state-in-ram-pp instance whose "
           "rows did not change in its pass of the frame before, and whose "
           "producers' rows did not either (so its inputs are the frame "
           "before's), skips its prefetch, its pass and its writes: a clean "
           "bit an instance and frame parity, decided a round trip ahead. "
           "Only classes whose whole state streams, with no late outputs, "
           "memories or outputs to the environment, and only instances whose "
           "every input is an early link of such a class (or a constant), "
           "decided after the producers' passes of the frame before">,
    Option<"streamStripe", "stream-stripe", "unsigned", "1",
           "Each controller's rows interleaved over this many of the "
           "stream-masters by their index (row x instances + instance, mod S: "
           "the kernel's address interleave, foldsim_vmem_stripe), so that a "
           "controller moves S masters' bits a host cycle; the bandwidth "
           "model spreads each chunk's bits over S masters">,
    Option<"ppChunkMinColumns", "pp-chunk-min-columns", "unsigned", "7",
           "A spread PP class's chunks: at least this many 72-bit columns "
           "each (7: a 512-bit beat), so at most ceil(columns / this) chunks, "
           "and at most stream-masters">,
    Option<"linkHbmBeatBits", "link-hbm-beat-bits", "unsigned", "0",
           "HBM link streams on their own controllers: a row wider than this "
           "many bits moves as beats (at most 8) of a controller this wide, "
           "requested at the positions before its landing's request and "
           "written at those after its page's write, the landing slot written "
           "beat by beat (no pass spaced: only where the landings and the "
           "producer's passes leave the positions, else whole rows). A "
           "controller costs its width (0: whole rows)">,
    Option<"linkLandingBlock", "link-landing-block", "unsigned", "0",
           "An HBM link stream's (or mailbox's) landing memory in block RAM, "
           "its read registered and addressed a host cycle ahead (the pop "
           "pointer's next value), where its distributed RAM would cost at "
           "least this many LUTs a RAMB36 it takes (the count's prices: a "
           "masked one 2 LUTs a bit a 64 entries); 0: distributed RAM">,
    Option<"linkHbmBeatRows", "link-hbm-beat-rows", "bool", "false",
           "With link-hbm-beat-bits: a stream of beats lands in rows of a "
           "beat ({slot, beat}: its landing memory as deep as slots x beats "
           "and a beat wide, not a row wide), read beat by beat into the "
           "members' registers from beats - 1 positions before the landing's "
           "own position">,
    Option<"linkPendingCounts", "link-pending-counts", "bool", "false",
           "With link-hbm-beat-bits: a stream of beats keeps a pending bit "
           "a landing slot (set at its first beat's request, cleared when "
           "its last beat lands), its landed beats counted in distributed "
           "RAM (a count a slot, written by the responses, and the count at "
           "the slot's request, written by the requests: the difference is "
           "the beats landed), not a pending bit a slot's beat in flops: "
           "slots bits, not slots x 2^beat bits">,
    Option<"linkEngines", "link-engines", "bool", "false",
           "The HBM link streams of a reader class (one SLR group: a class "
           "lives in one) share one fixed stream engine: one page engine of "
           "their own, one request sequencer (a request a position: the "
           "members' landings of a pass in turn, at distinct positions, each "
           "requested one lead before it, the engine's lead), one landing "
           "ring (as deep as its requests in flight need: a power of two, at "
           "most the lead's ceiling) with one pending bit a slot, the links "
           "entries of the engine's schedule (tables of the position); whole "
           "rows (no beats). Needs page-engines">,
    Option<"vmemFixed", "vmem-fixed", "bool", "false",
           "The fixed virtual-memory shell (VMEM): every HBM engine, ring and "
           "window is sized by the device and the class list, never by the "
           "instance count or the schedule's positions, so that the same "
           "netlist structure serves every N. Engines are structural (no "
           "first fit across kinds): a link engine a (reader class, producer "
           "class) pair, a target-memory engine of its own; landing rings at "
           "the lead's ceiling; state windows at the class's dense-spacing "
           "ceiling; the frame at least vmem-min-frame host cycles. Needs "
           "page-engines and link-engines">,
    Option<"vmemSirEngine", "vmem-sir-engine", "bool", "false",
           "A PP class's packed stores (the registers its rows leave out, a "
           "row an instance on chip) as a member of a fixed engine "
           "(foldsim_vmem_engine, ports ve<k>_*): the row lands at the "
           "instance's read pass and is written a host cycle after its "
           "state pass, forwarded through the engine's ring when the next "
           "read is within the ring (a frame of at most D = 4096 steps), "
           "else written to HBM and read back L = 1024 steps ahead (a frame "
           "of at least D + 5). No storage indexed by the instance">,
    Option<"vmemLinkEngine", "vmem-link-engine", "bool", "false",
           "A late link's reads (one reader input's bits from one producer "
           "output, read in the frame they are written) as the member of a "
           "fixed engine (foldsim_vmem_engine, ports ve<k>_* after the "
           "vmem-sir-engine ones) in place of a memory an entry a producer "
           "instance: each read lands two positions before its reader's "
           "pass in a read register; its row, written a host cycle after "
           "the producer's pass, is forwarded through the engine's ring "
           "where the read is at most D = 4096 steps on, else written to "
           "HBM at the pass's rank and read back L = 1024 steps ahead (at "
           "least D + 13 steps on). A link a read nearer its write, or "
           "neither fits, stays on chip (reported)">,
    Option<"vmemLinkEngines", "vmem-link-engines", "unsigned", "4",
           "With vmem-link-engine: the link engines, a device constant (the "
           "same for any design and N): each holds the members whose "
           "landings, reads and writes leave each other's positions free">,
    Option<"linkEngineSpan", "link-engine-span", "unsigned", "0",
           "With link-engines: the most landings a pass one link engine "
           "makes (0: no limit): a reader class's streams, in their order, "
           "go on as many engines as keep each engine's landings of a pass "
           "within it, the engines landing side by side, so that a pass "
           "holds the reader's link port that many positions and two more, "
           "not the landings of all its streams (a reader of many streams "
           "and instances otherwise bounds the frame by their product)">,
    Option<"vmemMinFrame", "vmem-min-frame", "unsigned", "0",
           "With vmem-fixed: the shortest frame (host cycles; 0: twice the "
           "stream lead plus 64), so that every prefetch leads by a round "
           "trip at every N: the same streams at every instance count">,
    Option<"linkHbmRowBits", "link-hbm-row-bits", "unsigned", "512",
           "HBM link streams: the most bits of a stream's row (its "
           "controller's data width, 8 to 4096): a wider word is cut into "
           "that many rows, written one a host cycle after the producer's "
           "pass and landing one a host cycle before the reader's, which "
           "spaces their passes">,
    Option<"linkHbmMinLead", "link-hbm-min-lead", "unsigned", "0",
           "HBM link streams: the least positions from a row's write to its "
           "landing for a link to be streamed; one with less stays an on-chip "
           "link (0: the decision lead + 6). Set to the memory's round trip "
           "in host cycles, no landing waits for it">,
    Option<"linkHbmShift", "link-hbm-shift", "unsigned", "0",
           "HBM link streams on page engines (page-engines): the most "
           "positions a stream's request may move earlier than `lead` before "
           "its landing, and a page write later than its own after the "
           "producer's pass, so that streams whose requests or writes fall "
           "at the same positions share an engine. Within the room from the "
           "row's write to its request (both moves together), requests in "
           "their landings' order, writes in order and before the producer's "
           "next pass; a landing slot for each position more (0: none)">,
    Option<"foldPorts", "fold-ports", "std::string", "\"\"",
           "Netlist ports as bundles folded into two record streams: a "
           "regex whose first capture is the bundle (an index 0..N-1) and "
           "whose second the field (POSIX extended, e.g. m_axi_mem_([0-9]+)_(.*)), "
           "or, without a group, a prefix: <prefix><bundle>_<field>. Each "
           "bundle's outputs of a target cycle leave as one request record "
           "(req_valid / req_ready / req_chan / req_treset / req_bits, the "
           "fields low first in netlist order), its inputs come as one "
           "response record (rsp_valid / rsp_ready / rsp_chan / rsp_bits); "
           "the outputs' token queues are memories indexed by bundle, "
           "written one bundle a host cycle (the pushes spread over the "
           "frame). Empty: none">,
    Option<"foldPortsReset", "fold-ports-reset", "std::string", "\"reset\"",
           "With fold-ports: the netlist input whose frame token rides on "
           "each request record (req_treset)">,
    Option<"foldPortsRows", "fold-ports-rows", "bool", "false",
           "With fold-ports: the bundles' response tokens are rows of one "
           "memory indexed by bundle and frame (four frames), written as the "
           "records come and read where the frame reads them: a class input "
           "whose instances read one field of different bundles is one read "
           "at the instance's bundle. A bundle's token held is one bit (no "
           "token, frame and previous-frame registers per field), the frame's "
           "inputs all in is one counter of bundles. Needs II >= 4 and no "
           "spec group over a bundle's inputs">,
    Option<"readBufferBits", "read-buffer-bits", "unsigned", "0",
           "A threaded memory read through a register keeps each instance's "
           "read register in a buffer of an entry per instance, read at the "
           "next slot's instance and registered. With N > 0, such a buffer of "
           "at least N bits is a RAM read synchronously instead (read first, "
           "address the next slot's instance, its output the registered "
           "value: block RAM rather than LUTs), the read register's bypass of "
           "data just out of the memory registered beside it. The same value "
           "every host cycle. 0: every buffer read combinationally">,
    Option<"foldStoreRam", "fold-store-ram", "uint64_t", "32768",
           "Folded pipelines' result stores of at least N bits (an entry per "
           "slot and instance) read through a register, in block or ultra "
           "RAM: each read a host cycle or two ahead (fold-store-lead), at the "
           "instance then due and its slot (the slot counter physical, an "
           "entry per instance, beside the store), into the RAM's output "
           "register, as far ahead as the schedule shows every write to the "
           "entry landed. Exact. 0: every store read combinationally (LUTs)">,
    Option<"foldStageLevels", "fold-stage-levels", "unsigned", "0",
           "Folded pipelines' logic in stages: each layer of a folded "
           "pipeline's copy (the issue's logic to the first layer, a layer's "
           "to the next, the last's to the store's write data) cut by "
           "registers on the host clock so that no stage spans more than N "
           "estimated levels (as stage-levels counts them); every layer then "
           "takes the deepest layer's stages and the results land that much "
           "later in the store. Checked once the schedule is known: each "
           "result still lands before its first read (the store's depth of "
           "edges II apart and the state gap), else an error. Not for a "
           "pipeline with black boxes. 0: none">,
    ListOption<"foldStageLevelsClass", "fold-stage-levels-class", "std::string",
               "Per class over fold-stage-levels: <glob>:<N> stages that "
               "class's folded pipelines at N levels, <glob>:off not at all "
               "(globs on the model's name; a copy goes by its class's; the "
               "last matching spec wins; a spec of no class is an error)">,
    Option<"foldStoreLead", "fold-store-lead", "unsigned", "2",
           "With fold-store-ram: host cycles a store is read ahead, 2 (the "
           "RAM's register and an output register) or 1 (the RAM's register "
           "alone); less where the state gap or a write landing in between "
           "leaves less room, down to a combinational read">,
    Option<"foldStoreHbm", "fold-store-hbm", "uint64_t", "0",
           "Constant-shell fold: folded pipelines' result stores of at least "
           "N bits (an entry per slot and instance; a depth of 2 or more) "
           "kept in HBM as virtual memories (virtual-memories' controllers): "
           "at an instance's state pass the copy requests the row its next "
           "pass reads (the slot after this pass's issue: a frame ahead) and "
           "writes the row its last issue's results landed for (from a "
           "landing buffer of an entry per instance, written as the results "
           "come back); its next pass waits in a bubble only if the row is "
           "late. A storage rule <model>:fold<k>_store=hbm puts one store in "
           "HBM, another kind keeps it on chip. A store by size goes to HBM "
           "only past the state scratch (state-scratch-bits), which the "
           "stores take first, in class order. 0: none by size">,
    Option<"foldStoreStream", "fold-store-stream", "bool", "false",
           "Constant-shell fold: every folded pipeline's result store of a "
           "depth of 2 or more streams from HBM, whatever its size and the "
           "state scratch (a store row saves 2/depth bits of traffic a frame "
           "per resident bit, a state row 2: the scratch is the rows'). Its "
           "results go out from a landing ring of a fixed number of entries "
           "(L, by the schedule, not the instance count): each issue's "
           "{instance, row} and results wait there L state passes, then that "
           "pass writes the row and reads the row the instance's next pass "
           "reads, so that an instance's read and write still leave together; "
           "the read's answers go to the class's vmem ring (vmem-rings) where "
           "it has one. A class whose schedule leaves no such L keeps a "
           "landing entry per instance (reported). Storage rules naming a "
           "store (<model>:fold<k>_store=<kind>) still apply">,
    Option<"foldStoreStyle", "fold-store-style", "std::string", "\"auto\"",
           "With fold-store-ram: the stores' RAM style, ultra, block, or auto "
           "(ultra where it takes fewer than half as many primitives as "
           "block RAM at its best aspect, else block); a storage rule for "
           "the store by name (<model>:fold<k>_store=<kind>) takes "
           "precedence">,
    Option<"pageWriteGate", "page-write-gate", "bool", "false",
           "Off-chip pages on page engines (page-engines): each page's "
           "write-back bits through a register of its own, loaded the host "
           "cycle before the page's write and held at zero (its synchronous "
           "reset) otherwise, so that a column's write data is the OR of its "
           "pages (a six-input OR a LUT: about (p - 1) / 5 LUTs a page bit) "
           "instead of a p:1 select by the page index (about (p - 1) / 3), "
           "at a register a paged bit; page 0's register loads what the "
           "write-back register loads at the state pass (a 2:1 select a bit "
           "of one page). A class with a page window keeps the select (the "
           "report's `page write gate` line names the classes gated)">,
    Option<"pageWriteGatePages", "page-write-gate-pages", "std::string", "\"\"",
           "With page-write-gate: per class, how many pages are gated "
           "(<model>:<n>, comma separated; the first n pages of each column, "
           "the others chosen by a select of n fewer inputs, ORed in): a "
           "balance between the gated registers (a flop a paged bit of a "
           "gated page) and the select's LUTs. Unlisted: every page">,
    Option<"linkHbmFitSlots", "link-hbm-fit-slots", "bool", "false",
           "HBM link streams on page engines: each takes the fewest landing "
           "slots (a power of two, at least 8) its requests need, each request "
           "at least 8 positions after the landing of its slot's last use (as "
           "lead + 8 slots give at the lead); a stream that shares an engine "
           "only with more takes lead + 8. The report lists them (link stream "
           "slots)">,
    Option<"minII", "min-ii", "unsigned", "0",
           "With modulo: the shortest frame (host cycles) the search starts "
           "from; positions past the schedule's own stay idle (a longer "
           "prefetch distance for every request a pass issues)">,
    Option<"readyChoice", "ready-choice", "std::string", "\"\"",
           "The choice of ready passes, given instead of searched: the "
           "classes (as the report names them) that get a ready pass, comma "
           "separated, after `split:` when the classes' ready outputs are "
           "split by level (the report's `(N ready passes)`, N > 1). The "
           "choice is placed once (with modulo, the period search from the "
           "lower bound as for any choice); it must place. For a schedule a "
           "search found before (the report's `(ready pass)` / `(N ready "
           "passes)` lines): the same frame without the search. Empty: search">,
    Option<"moduloLinear", "modulo-linear", "unsigned", "16",
           "With modulo: the periods tried one at a time from the frame's "
           "lower bound before the search skips ahead (a doubling step until "
           "one schedules, then halving the interval to the last that did "
           "not); the frame found may then be a few periods above the least">,
    Option<"linkKinds", "link-kinds", "std::string", "\"\"",
           "Per pair of models, the RAM of the links between them that "
           "link-block-depth's rules let block or ultra RAM hold, whatever "
           "their depth: <producer model>:<reader model>:distributed|block|"
           "ultra, comma separated (the fold-degree model's link tier, "
           "foldsim --state auto)">,
    Option<"stagedLinks", "staged-links", "bool", "false",
           "An early link of one producer instance (its reader takes one) "
           "kept in two registers where the schedule allows: written at the "
           "producer's pass, copied at a fixed position of the frame to the "
           "one the reader reads, between the last read of the frame before "
           "and the first of this one; no memory and no bank select">,
    Option<"stagedLinkMemories", "staged-link-memories", "bool", "false",
           "With staged-links: the staged links of one producer port (its "
           "bits) to one reader class, two or more, keep their first "
           "registers as one memory of an entry per producer instance they "
           "take (distributed RAM), written at the producer's passes; each "
           "link's second register is loaded from it at its own copy "
           "position (distinct positions in the frame: one read port)">,
    Option<"stagedLinkDirect", "staged-link-direct", "bool", "true",
           "With staged-links: a reader of one instance reads a staged link's "
           "second register in place, without a read register of its own "
           "(the copy then a host cycle later in the frame: after the last "
           "read of the frame before, by the first of this one), so the "
           "link's bits are held in two flops (or a memory row and a flop) "
           "instead of three">,
    Option<"maxTableBits", "max-table-bits", "uint64_t", "1000000",
           "The largest slot / frame table constant in bits: a larger table "
           "is cut into column slices, each its own constant read at the same "
           "index (synthesis bounds a variable's size: Vivado's Synth 8-4556 "
           "at 1,000,000 bits; a 128-SM frame of 2^17 positions met it)">,
    Option<"affineSlots", "affine-slots", "bool", "false",
           "With modulo: each copy's (or ready lane's) passes of a kind are "
           "placed as one affine run over its instances, the k-th at o + k*P "
           "(P a power of two per copy, at least its kinds of passes and its "
           "page, link page or serialized spacing), only the offsets chosen: "
           "a class's slot tables are then a segment a pass (slot-segments), "
           "whatever its instances, and the frame grows instead">,
    Option<"affineAuto", "affine-auto", "bool", "false",
           "With modulo and slot-segments: schedule, then place affine "
           "(affine-slots) only the classes whose own slot rows (each pass "
           "kind's positions, the instance at each position, the PP passes') "
           "need more than slot-segments segments, the others as single "
           "evaluations, and schedule again: their slot tables then decode, "
           "at a smaller cost in the frame than affine-slots">,
    Option<"affineAutoBits", "affine-auto-bits", "uint64_t", "262144",
           "With affine-auto: only a class whose undecoded slot rows hold at "
           "least this many table bits is made affine (the frame's cost paid "
           "where the tables are large)">,
    Option<"affineAutoSegments", "affine-auto-segments", "unsigned", "0",
           "With affine-auto: a class is made affine where its own slot rows "
           "need more than this many segments (0: slot-segments), so a "
           "decoder's segments stay as few at any count of instances">,
    Option<"affineStride", "affine-stride", "std::string", "\"pow2\"",
           "With affine-slots / affine-auto: a group's stride, the most of its "
           "resource's group count and its own least spacing, rounded up to a "
           "power of two (pow2) or kept as it is (exact: a resource's kinds of "
           "passes interleave without idle positions; the slot tables' runs "
           "of a stride not a power of two decode with the position's "
           "quotient and remainder counters, slot-segments; affine-auto then "
           "counts a class's rows decoded by runs of any stride)">,
    Option<"slotColumnAffine", "slot-column-affine", "bool", "false",
           "With slot-segments: a table indexed by a value the position "
           "counters do not know (an instance) that the segments do not "
           "decode is cut into column-affine pieces: on a range, with q and "
           "r the offset's quotient and remainder by a period (a constant "
           "division), a[r] + s[r] * q for a few slopes s (an instance table "
           "of a class nested a fixed count of children a parent: a switch "
           "network's ports), as large at any count of parents">,
    Option<"slotTableCompose", "slot-table-compose", "bool", "false",
           "With slot-segments: a table read at the value of a position table "
           "(an instance decoded from the position) that does not decode is "
           "read through the inner table's position instead (its rows "
           "composed), where the position's decoders and counters take it">,
    Option<"slotAhead", "slot-ahead", "unsigned", "0",
           "With slot-segments, K (0: off): a position table read through a "
           "class's pass sequence (a table per instance at the instance "
           "passing there) takes the sequence's pass and instance at the "
           "position, and a position table decoded in K segments or more "
           "takes its value, from registers beside the position registers, "
           "loaded a host cycle before with the table at the position's next "
           "(held, the rows shifted by one decoded at the position, or a "
           "frame's end's constants), instead of through the decoder in the "
           "reader's host cycle: the same values, no schedule or host cycle "
           "moves (Beacon, 64/128 SMs: the rank counters, the PP slot sets "
           "and the mailbox rows of a switch network's classes)">,
    Option<"slotSegments", "slot-segments", "unsigned", "0",
           "Slot tables (constants read by the frame's position or an "
           "instance) of at most this many affine segments of nonzero rows "
           "(index s + j*ds holding v + j*dv, ds and dv powers of two) are "
           "decoders of the index, a range and residue compare and a "
           "shift-add a segment, instead of constant arrays of 2^(index "
           "bits) rows; a table of more segments stays a constant and is "
           "counted. 0: every table a constant">,
    Option<"lookaheadTables", "lookahead-tables", "bool", "true",
           "With virtual memories: the readiness a frame's position waits on "
           "reads its slot tables (the next position's use and instance) from "
           "registers loaded a host cycle before, chosen by the decision, not "
           "through the position's increment and the table's decoder in the "
           "decision's host cycle (the same values: no schedule or host cycle "
           "moves; Beacon, 16 SMs: 13 levels on the position, sequencers, "
           "bubbles and output dues)">,
    Option<"readyAhead", "ready-ahead", "bool", "false",
           "With virtual memories and lookahead-tables: each pending-read bit "
           "the decision waits on is read a host cycle ahead too, into a "
           "register: the pending bits' next value (this host cycle's issue "
           "set, answer cleared, reset) at the next position's instance, "
           "chosen by the decision. The decision is then an AND of registers, "
           "not a select over a copy's pending bits; and each class's bubble "
           "register is kept apart (not merged with the other classes'), "
           "next to its slot tables. The same values: no schedule or host "
           "cycle moves">,
    Option<"advancePartials", "advance-partials", "bool", "false",
           "The frame decision's AND retimed over its terms' registers: each "
           "term whose logic reads only registers (synchronous reset, constant "
           "reset value) and constants is computed a host cycle ahead (its "
           "logic over the registers' next values), and the terms of one "
           "source SLR group (the group whose instance outputs they read; "
           "else the level) are ANDed there into one register, the partial. "
           "With SLR groups each group reading another group's partial gets "
           "its own replica of it, so every group's advance is an AND of its "
           "own registers and what crosses an SLR into the frame control ends "
           "at a register. The same decision in every host cycle: no schedule "
           "or host cycle moves. Terms of other logic (a copy's pending "
           "vector without ready-ahead) stay in the AND as they are "
           "(reported)">,
    Option<"advancePartialsAt", "advance-partials-at", "std::string", "\"source\"",
           "With advance-partials and SLR groups: where the replica of a "
           "partial that another group reads is: `source` (beside the "
           "partial, in its group: the register's output crosses the SLR "
           "into the reader's advance, one LUT) or `reader` (in the reading "
           "group: the partial's next value crosses into it)">,
    Option<"advancePartialsCofactor", "advance-partials-cofactor", "bool", "true",
           "With advance-partials: each partial's next value a select by the "
           "decision's late values (advance, go) of the ANDs of its terms' "
           "cofactors, so that they meet the register in one LUT">,
    Option<"advancePartialsTerms", "advance-partials-terms", "unsigned", "0",
           "With advance-partials: at most this many terms a partial (a "
           "group's terms spread over as many partials as that takes; 0: one "
           "partial a group)">,
    Option<"roomAheadAndGroups", "room-ahead-and-groups", "bool", "false",
           "With room-ahead-and and SLR groups: one room register a group "
           "(`vroom_and_s<g>`), the AND of the registered room compares of "
           "the controllers whose answers that group reads (the controllers "
           "placed with it), built in that group; the rest in the level's "
           "`vroom_and`. A controller's `free` then loads its own SLR's "
           "logic and what crosses into the decision is a register. The "
           "same values">,
    Option<"ringCandsHome", "ring-cands-home", "bool", "false",
           "With vmem-rings sharing an image and SLR groups: each grant "
           "candidate register of the image's pick in the group of the "
           "ring logic it takes (its ring's), not the image's: the pick "
           "reads registers across an SLR. The same values">,
    Option<"lookaheadStepRegs", "lookahead-step-regs", "bool", "false",
           "With lookahead-tables: each lookahead register's step within the "
           "frame (the table at the position after its next) read from a "
           "lookahead register of its own, as ready-ahead does for the pending "
           "select's index, not from a table of the position in front of its "
           "select: a register's next is then a select of registers, and a "
           "readiness term's lead (ready-ahead-terms) no longer starts at the "
           "position's compares. The same values: no schedule or host cycle "
           "moves">,
    Option<"lastAhead", "last-ahead", "bool", "false",
           "With lookahead-tables and vmem-rings: the frame's last position "
           "a ring's skip term reads (the position at ii - 1) from a register "
           "of its own, its next a select by the decision of two constants "
           "and a lookahead register (the compare at the position after), "
           "not the position's compare: a readiness term's lead "
           "(ready-ahead-terms) no longer starts at the position's increment "
           "and compare. The same values: no schedule or host cycle moves">,
    Option<"linkLiveLast", "link-live-last", "bool", "false",
           "A link read of several sources one of which is this host "
           "cycle's (its logic reads an instance's output): the choice an "
           "AND-OR by a register a source (its compare of the select's next "
           "value), not the select's tree, so a source passes two levels. "
           "The same values">,
    Option<"linkLiveDefer", "link-live-defer", "bool", "false",
           "With one-cycle-links: a link read of several sources (a bit "
           "range whose source differs by instance) schedules each source's "
           "write a host cycle further ahead of the read than forwarding "
           "needs, within its SLR group: no source is forwarded from its "
           "producer's instance output into the select, whose levels then "
           "follow a register. The schedule may move (II reported); the "
           "same target values">,
    Option<"endAhead", "end-ahead", "bool", "false",
           "With lookahead-tables: the frame's end (the position at ii - 1 "
           "or ii) that each lookahead register's next selects by, from a "
           "register of its own (its next a select by the decision of two "
           "constants and a lookahead register), not the position's "
           "compares. The same values">,
    Option<"ringLandedSplit", "ring-landed-split", "bool", "false",
           "With vmem-ring-class-control and virtual readiness: a group's "
           "readiness a term per ring (each ring's landed bit at the entry), "
           "not one term of the rings' landed bits ANDed: each term's lead "
           "reads one ring's landing. The same values">,
    Option<"ppWriteReg", "pp-write-reg", "bool", "false",
           "state-in-ram-pp: each on-chip column's write (data, lane enables, "
           "enable, address) registered a host cycle, off the state pass's "
           "next-state logic. Every row is passed once a frame, so a row's "
           "next read comes at least II host cycles after its write: the "
           "write lands before it when II >= 4 (refused below). The same "
           "values: no schedule or host cycle moves">,
    Option<"readyAheadTerms", "ready-ahead-terms", "bool", "false",
           "With virtual memories: each term of the frame decision's "
           "readiness whose logic reads only registers (a vmem ring use's "
           "landed bit at its next entry, a pending term) computed a host "
           "cycle ahead (advance-partials' leads: its logic over the "
           "registers' next values, a select by advance and go of its "
           "cofactors) into a register in the SLR group the term is built in "
           "(ready-ahead-terms-per terms a register), replicated for each "
           "group reading it as advance-partials-at says: what crosses an "
           "SLR into the decision is a register. The same values: no "
           "schedule or host cycle moves">,
    Option<"readyAheadSplit", "ready-ahead-split", "bool", "false",
           "With ready-ahead-terms: each term register split by the "
           "decision's late values (advance, go) into a register a "
           "cofactor (its next with them constant), the decision reading "
           "the same select of them by the late values registered "
           "(advance_q, go_q): no term register's next reads the advance "
           "(the AND of every group's terms, crossings included) or go. "
           "The same values: no schedule or host cycle moves">,
    Option<"readyAheadTermsPer", "ready-ahead-terms-per", "unsigned", "1",
           "With ready-ahead-terms: at most this many terms of one group a "
           "register (ANDed)">,
    Option<"goPartials", "go-partials", "bool", "false",
           "The frame's start (go: every input's token and every output's "
           "room) retimed as advance-partials retimes the advance (before it, "
           "and with or without virtual memories, where there is no advance "
           "to retime): each "
           "term whose logic reads only registers (as advance-partials takes "
           "them) a host cycle ahead, the terms of one source group (the group "
           "of the instance outputs, else of the registers, its lead reads) "
           "ANDed there into one register (`gpart_s<g>`, `gpart_level`) with "
           "its next a select by advance and go of the cofactors' ANDs, a "
           "replica a reading group as advance-partials-at says. `go` is then "
           "an AND of registers (and the terms of no lead), the same value in "
           "every host cycle: no schedule or host cycle moves. With "
           "slr-group-ports a folded output's room terms are logic of its "
           "group: they no longer cross an SLR into every group's go">,
    Option<"roomAhead", "room-ahead", "bool", "false",
           "With virtual memories: each controller's room term of the frame "
           "decision (its `free` at least the requests the decisions in "
           "flight may issue) registered, from `free` a host cycle before and "
           "two entries more (that host cycle's decision's read and write): "
           "the kernel's `free` stays off the decision's path. Exact (a "
           "position may only wait longer); host cycles move only while a "
           "controller is within two entries of full, and once after reset. "
           "Likewise each virtual-memory ring's room terms (reads in flight, "
           "its prefetch queue, its answers out): the compare registered from "
           "the count a host cycle early with one entry more, so neither the "
           "decision's AND nor an advance partial composes a count's "
           "next-value logic with its compare">,
    Option<"roomAheadAnd", "room-ahead-and", "bool", "false",
           "With room-ahead: the controllers' room terms (each `free` at "
           "least its room and two entries more) ANDed first and registered "
           "once (`vroom_and`), instead of a register each: the same value in "
           "every host cycle (a register of the AND of the compares is the "
           "AND of their registers, all reset to 0), so the decision reads "
           "one register past the compares and their AND">,
    Option<"roomRegions", "room-regions", "bool", "false",
           "With room-ahead: each controller's `free` crosses into the SLR "
           "regions as an environment input does under slr-group-env: a "
           "first register in the level that slr-group-own does not "
           "replicate (the kernel's port loads one SLR), and a second that it "
           "replicates into each group reading it (wires alone between the "
           "two; the compare is the group's own). `free` is then three host "
           "cycles old: the term asks for six entries more (three decisions' "
           "read and write). Exact; host cycles move only while a controller "
           "is within six entries of full, and twice more after reset">,
    Option<"vmemS28", "vmem-s28", "bool", "false",
           "With virtual memories (the s28 region controllers): each class memory's "
           "controller side built into the simulator, in its SLR group: a "
           "type adapter per memory (foldsim_vmem_adapter) and a local "
           "switch per class (foldsim_vmem_lsw) in the class's domain, a "
           "central switch per domain root (foldsim_vmem_csw) in the root's. "
           "The vm<k> ports give way to each root's request and response "
           "bus (s28r<g>_<j>_*: req_v, req_word, idle out; req_rdy, hold, "
           "rsp_v, rsp_word in) for the kernel's region controller of group "
           "g's SLR (foldsim.s28 lists them): no memory path leaves its "
           "group. The adapters keep the native port, so schedules and host "
           "cycles are those of the same controllers' latencies">,
    Option<"dropDeadInputs", "drop-dead-inputs", "bool", "true",
           "A model input its body never reads (left over from a class cut: "
           "its bits go to a sibling class directly) takes no link, no "
           "storage and no read register: a constant to the copy">,
    Option<"shareLinks", "share-links", "bool", "false",
           "Outputs of a model driven by the same value (a bus broadcast to "
           "several children) are one producer: their readers share its "
           "links instead of one link per output">,
    Option<"stageLevels", "stage-levels", "unsigned", "0",
           "Staged evaluation: a class whose state cone (from its state and "
           "inputs to its next state, memory ports and early outputs) is "
           "deeper than this many estimated logic levels evaluates over "
           "several host cycles: its logic cut into segments of at most this "
           "many levels by registers that step with the frame's positions "
           "(none moves in a bubble or between frames), its state and inputs "
           "read the stages' positions before its state pass, which writes "
           "as before. Not for a class with black boxes or folded pipelines. "
           "Every pass of such a class (its ready passes too) reads the "
           "stages before its slot and writes its outputs at its slot from "
           "the last stage: its late outputs take the stages as latency. A "
           "held virtual-memory read's request leaves a host cycle after the "
           "state pass from the last stage's registered row and held row. "
           "The schedule places such a pass at least the stages into the "
           "frame, its inputs' links the stages earlier, and its state gap "
           "from the read. 0: none">,
    Option<"stageLevelsMapped", "stage-levels-mapped", "std::string", "\"\"",
           "With stage-levels: size each class's stages from the depth of its "
           "logic mapped to this Beacon target's cells (beacon-map + "
           "beacon-estimate-timing on one instance of the class's model), "
           "not from the estimate alone: a class whose mapped depth fits "
           "stage-levels is not staged; a deeper one takes ceil(depth / "
           "stage-levels) - 1 stages at most, its cuts placed by the estimate "
           "balanced over them. Empty: the estimate alone">,
    ListOption<"stageLevelsClass", "stage-levels-class", "std::string",
               "Per class over stage-levels: <glob>:<N> stages a class (globs "
               "on the model's name; a copy goes by its class's) at N levels, "
               "<glob>:off not at all; the last matching spec wins. A spec "
               "that matches no class is an error">,
    Option<"stageSrlStyle", "stage-srl-style", "std::string", "\"\"",
           "With stage-levels: the srl_style synthesis attribute of every stage "
           "register (e.g. register: no shift-register extraction). A chain of "
           "stage registers on one stage_live enable is otherwise a candidate "
           "for SRLs, whose enable enters the CLE through the SLICEM's write "
           "enable, a control pin shared with the LUT RAMs and the flops' clock "
           "enables around them (FSD 1,024 on the V80, 11-18: 52.8k SRL LUTs "
           "of the staged Tile / node model did not route; as flops it routed). "
           "Empty: no attribute (synthesis decides)">,
    ListOption<"multicycle", "multicycle", "std::string",
               "With stage-levels: classes (globs; a copy goes by its class's "
               "name) staged without stage registers. A copy evaluates one "
               "instance at a time over M host cycles, M the cone's estimated "
               "levels over stage-levels, or M given as <glob>:<M> (the logic "
               "screen's count of the cone over the levels a host cycle may "
               "take): the state and inputs it reads are "
               "taken into capture registers at the read position (the state "
               "pass's M + 1 before), the logic computes from them over M "
               "host cycles into end registers taken a position before the "
               "state pass, which writes from them; nothing else reads a "
               "capture register or writes an end register. The schedule "
               "spaces the copy's state passes at least M positions apart, so "
               "a capture holds until its end registers are taken. The "
               "multicycle paths (capture to end, M host cycles) are listed "
               "for the flow (`foldsim.multicycle`). Only for a class that "
               "could be staged and reads no memory combinationally">,
    ListOption<"passSplit", "pass-split", "std::string",
               "Pass splitting: classes (globs; a copy goes by its class's "
               "name), as <glob>:<P>[:<S>]. The logic only registers' next "
               "values use (no output, memory port or other register reads "
               "it; an early output's next value counts as a reader) has its "
               "isomorphic fanout-free cones (lanes: the same operations, "
               "attributes and types, leaves by position) run on ceil(R/P) "
               "shared lanes, one replica a pass of S host cycles after the "
               "state pass, from that logic's leaves captured at the state "
               "pass; a leaf position a lane's replicas do not share is chosen "
               "by the pass, each replica's result held in a register. Those "
               "registers are written (P + 1) x S host cycles after the state "
               "pass, whole, at the captured instance (kept in stores, never "
               "paged); the schedule keeps the copy's state passes that far "
               "apart and the state gap that and 4 more. Planned on the model "
               "before scheduling: a class without lanes is left as it is. A "
               "static FPGA's LUTs keep every stage's logic, so only the logic "
               "the passes share is saved. Not for a staged class">,
    ListOption<"stateInRam", "state-in-ram", "std::string",
               "State in RAM (SiR): classes (globs on the model's name; a "
               "copy goes by its class's) as <glob>[:<min-bits>[:<P>]]. A "
               "matching class of more than one instance, whose written "
               "register bits an instance (not the ready passes' registers) "
               "are at least min-bits (default 1), keeps them in a RAM of a "
               "row an instance times P plus a pass (P auto: the fewest that "
               "fill a column's depth, 512 or 4096 rows, within "
               "state-in-ram-h), in columns of whole "
               "72-bit ports, a mask lane a write enable. P = 1 (default): the "
               "row read in place two host cycles ahead, through the RAM's "
               "register and an output register, written whole a host cycle "
               "after the state pass, at a state gap of at least 4. P > 1: "
               "the rows read one a host cycle into capture registers and "
               "written back one a host cycle through a P:1 row select (the "
               "paged form of `page`, with masks). Style by a storage rule "
               "<model>:sir=<block|ultra>; else block where the rows fit "
               "RAMB36 512 x 72, ultra otherwise. It replaces a class's pages "
               "(page, on or off chip)">,
    Option<"stateInRamReadBits", "state-in-ram-read-bits", "unsigned", "0",
           "With state-in-ram: the RAM bits an evaluation reads a host cycle "
           "(N > 0): P = ceil(bits / N) for a class whose spec gives no P">,
    Option<"stateInRamPP", "state-in-ram-pp", "bool", "false",
           "With state-in-ram: a class of P > 1 in the constant-shell fold's "
           "pass-partitioned form (CSF PP): no pages, no capture or write-back "
           "buffer. Its registers are packed into P rows in dependency order; "
           "the class is staged with P stages, and pass j reads row j of every "
           "72-bit column in place (the RAM's output register feeds the logic) "
           "and writes it from the logic in the same host cycle through a P:1 "
           "row select. Values that cross passes are captured once, at their "
           "pass; a register whose next value needs a later pass than its row "
           "stays in a store (a hazard register). A combinationally read memory "
           "of the class is read a stage after its address, from replicated "
           "address registers (state-in-ram-pp-fanout)">,
    Option<"stateInRamPPReplicas", "state-in-ram-pp-replicas", "unsigned", "0",
           "With state-in-ram-pp: each column's output register replicated "
           "per subtree (the first N components of its registers' names) of "
           "the registers it holds, a replica over the bits they take in the "
           "column, kept apart, each register read from its subtree's "
           "replica: a column's fan-out split by the logic it feeds. 0: off">,
    Option<"stateInRamPPPack", "state-in-ram-pp-pack", "bool", "true",
           "With state-in-ram-pp: the registers a class's rows leave out "
           "(hazards, deep ones, the others kept) packed into 72-bit columns "
           "of an instance's row each (block RAM up to 1,024 instances, else "
           "ultra), read at the instance two host cycles ahead and written a "
           "host cycle after the state pass, as state-in-ram P = 1's rows; "
           "given a state gap of 4, else (or false) a store each">,
    Option<"ppSyncBanks", "pp-sync-banks", "unsigned", "0",
           "With state-in-ram-pp, R (0: off): a memory read combinationally "
           "whose threaded rows (entries x instances) pass R is banked (each "
           "bank's address, enable and instance registered at the stage "
           "before the read) and threaded as a registered read of those "
           "registers' next values: the same data (the row is the evaluated "
           "instance's, written only by its own state pass), and the deep "
           "LUT RAM's read (Beacon 1 + log2(rows) - 6 levels) ends in the "
           "RAM's register, a block RAM, not in the logic after it; banks "
           "past state-in-ram-pp-fanout of fewer rows stay combinational">,
    Option<"stateInRamPPFanout", "state-in-ram-pp-fanout", "unsigned", "96",
           "With state-in-ram-pp: the most RAM primitives a combinationally "
           "read memory's address register drives (the memory is banked by "
           "width, a registered address copy per bank)">,
    Option<"stateScratchBits", "state-scratch-bits", "uint64_t", "250000000",
           "Constant shell: the on-chip state scratch, in bits, for every "
           "class's state rows (state-in-ram-pp columns and on-chip pages, "
           "all copies). Whole classes stay resident, largest first while "
           "they fit; the others' rows stream from HBM (a PP class through a "
           "fixed landing window, state-stream-window; a paged class as "
           "pages=hbm). A class a storage rule keeps on chip is resident "
           "whatever the budget">,
    Option<"stateScratchDeviceBits", "state-scratch-device-bits", "uint64_t", "0",
           "Constant shell, state-scratch-bits auto: the device's ultra RAM "
           "bits at the placer's fill (its block RAM's: "
           "state-scratch-device-block-bits). The scratch is then this, "
           "less the memories the fold places on chip outside it (the "
           "models' memories past 18 kbit a copy, as instances x rows x "
           "width, unless virtual) and state-scratch-reserve; it overrides "
           "state-scratch-bits. 0: state-scratch-bits as given">,
    Option<"stateScratchDeviceBlockBits", "state-scratch-device-block-bits",
           "uint64_t", "0",
           "With state-scratch-device-bits (the ultra RAM's): the device's "
           "block RAM bits at the placer's fill. The scratch is budgeted per "
           "kind: a class's rows go in its style's RAM, else the other's">,
    Option<"stateScratchReserve", "state-scratch-reserve", "uint64_t", "45000000",
           "With state-scratch-device-bits: block RAM bits kept from the "
           "scratch for what the fold places after it (link memories, read "
           "buffers and rings, the landing windows, the folded pipelines' "
           "smaller stores; 44 Mbit in e1's A100-sized 128-SM fold)">,
    Option<"stateScratchBuiltOthers", "state-scratch-built-others", "std::string",
           "\"\"",
           "With state-scratch-device-bits: the other memories (not the "
           "scratch's) a first fold built, \"<ultra bits>,<block bits>\" as "
           "the fit check prices them; the scratch is the device less them, "
           "with no estimate and no reserve (the driver's as-built rerun)">,
    Option<"stateScratchReport", "state-scratch-report", "std::string", "\"\"",
           "With state-scratch-device-bits: a JSON file of the bits the "
           "planner placed and counted, per kind, and the device's">,
    Option<"stateScratchReserveUltra", "state-scratch-reserve-ultra", "uint64_t",
           "10000000",
           "With state-scratch-device-bits: ultra RAM bits kept from the "
           "scratch for what the fold places after it (deep link memories)">,
    Option<"stateScratchPartial", "state-scratch-partial", "bool", "true",
           "With state-scratch-bits: a state-in-ram-pp class past the scratch "
           "keeps the instances the rest of the scratch holds resident (in "
           "RAMs of their own) and streams only the "
           "others, spread over the frame (false: the whole class streams)">,
    Option<"stateScratchFixed", "state-scratch-fixed", "bool", "false",
           "With state-scratch-bits: the scratch as a fixed allocation, the "
           "same RAM at every instance count. Each scratch class (state-in-"
           "ram-pp, and paged classes, a storage rule's on-chip page kind "
           "included) takes the share of the scratch its rows' share of all "
           "the classes' rows gives, in instances (the same at every count "
           "when the classes scale together); its resident RAMs are that "
           "deep, under-filled at small counts. A PP class streams the rest "
           "(at least one instance in 16, so that its landing windows and "
           "HBM path are there at every count; resident: the first r of each "
           "B instances, B a power of two); a paged class is resident while its share holds "
           "it, else its pages stream (pages=hbm). Folded pipelines' stores "
           "take no scratch">,
    Option<"stateScratchFixedPP", "state-scratch-fixed-pp", "bool", "true",
           "With state-scratch-fixed and state-in-ram-pp (default on): every "
           "paged class of several instances is state in RAM (PP, P its pages), "
           "so that the fixed scratch keeps a share of its instances and streams "
           "the rest, as it does a PP class's (pages are kept or streamed "
           "whole: a RAM step at a count, a share unused)">,
    Option<"stateStreamWindow", "state-stream-window", "unsigned", "0",
           "With state-in-ram-pp, a class streamed from HBM: the most "
           "instance slots of its landing window (each instance's P rows "
           "prefetched into a slot, read in place at its passes); 0: a "
           "RAMB36's depth (512 / P rows)">,
    Option<"stateInRamZeroLinks", "state-in-ram-zero-links", "bool", "false",
           "With state-in-ram and zero-latency-links: links into a class of "
           "P > 1 may be taken in their producer's host cycle (default: from "
           "their read registers, as a staged reader's, so that no "
           "producer's logic chains into the evaluation on the last pass)">,
    Option<"stateInRamH", "state-in-ram-h", "unsigned", "0",
           "With state-in-ram and P auto: the most host cycles a copy's "
           "passes may take, instances x P (0: no bound)">,
    ListOption<"csfReadyCopies", "csf-ready-copies", "std::string",
               "Constant-shell fold (schedule only): models whose ready passes "
               "run on k ready-cone copies of their own, as <model>:<k>. "
               "Instance i's ready passes take lane i mod k; they no longer "
               "take the slots of the model's copies, whose state passes "
               "keep them">,
    Option<"csfReadyCones", "csf-ready-cones", "bool", "false",
           "csf-ready-copies built (schedule and simulator alike): each named "
           "model's late outputs whose cones are logic alone move to a "
           "stateless model <model>_rc of the inputs they read and of the "
           "registers they read (the model's early output csf_ready_regs), "
           "an instance of it beside each of the model's; its k copies "
           "(copies=<model>_rc:k) are the lanes. A ready-choice naming the "
           "model names its cone's classes too. Without it csf-ready-copies "
           "is for schedule-only runs">,
    Option<"csfMailboxLatency", "csf-mailbox-latency", "unsigned", "1",
           "With csf-mailboxes: the host cycles a mailbox read takes past a "
           "register link's (1: the RAM's output register; 2 with a cascade "
           "or a fabric register after it)">,
    Option<"csfSingleBank", "csf-single-bank", "bool", "false",
           "Constant-shell fold: an early link (a memory of several entries) "
           "all of whose reads of a frame come before its producer writes "
           "the entry in that frame keeps one bank, not two; the others "
           "keep two (the schedule decides, link by link)">,
    Option<"csfMailboxHbmChains", "csf-mailbox-hbm-chains", "bool", "false",
           "With csf-mailbox-hbm: early chain links (a ring of siblings' "
           "registered outputs, each entry read by the next instance a frame "
           "after its write) stream through HBM like other early links; "
           "zero-latency chains (late links) stay on chip either way">,
    Option<"csfMailboxHbmSplit", "csf-mailbox-hbm-split", "bool", "false",
           "With csf-mailbox-hbm: a producer-indexed stream sliced by reader "
           "whose reader page is wider than a row (csf-mailbox-hbm-row-bits; "
           "a parent's wide outputs to one child) is split into streams whose "
           "pages each fit a row, a reader pass landing a row of each, rather "
           "than left to on-chip memories">,
    Option<"csfMailboxHbmShare", "csf-mailbox-hbm-share", "bool", "false",
           "With csf-mailbox-hbm: where every source of a reader input's bits "
           "is a member of one stream at one offset (a parent's ports, one a "
           "child, to one input of its children), the sources share one set "
           "of read registers, loaded at each reader pass's landing, and the "
           "reader chooses no source (constant registers and selects)">,
    Option<"linkUniformRows", "link-uniform-rows", "bool", "false",
           "A link source's read table gives a reader instance that does not "
           "take it the entry of its own producer instance (the one it takes "
           "from another source of that producer class), not entry 0: the "
           "read is never chosen, and the sources of a reader input read at "
           "one table, so their memories have equal ports and "
           "foldsim-merge-memories can lay them side by side">,
    Option<"linkRings", "link-rings", "unsigned", "0",
           "Constant-shell fold: a link memory whose entries are each live "
           "for a short window of the frame (from the write a read takes to "
           "that read) keeps K entries, K a power of two up to this many, "
           "addressed by the entry's index mod K, where the schedule shows "
           "no other entry of its address written in any read's window "
           "(early links drop their banks); its storage is set by the "
           "schedule's spacing, not by the instances (0: off)">,
    Option<"csfMailboxHbmRowBits", "csf-mailbox-hbm-row-bits", "unsigned",
           "4096",
           "With csf-mailbox-hbm: the most bits of a mailbox stream's row (8 "
           "to 4096): a reader's lanes, or a reader group's slice of a "
           "producer's word (the bits several groups read at the same offset "
           "in every slice), so that a reader pass lands one row">,
    Option<"csfMailboxHbmBudget", "csf-mailbox-hbm-budget", "uint64_t", "0",
           "With csf-mailbox-hbm: the link bits the device keeps on chip (a "
           "device constant): offered links stay on chip, smallest first, "
           "while their banked entries fit; only the rest stream through HBM "
           "mailboxes. 0: every offered link streams">,
    Option<"csfMailboxHbmLead", "csf-mailbox-hbm-lead", "unsigned", "112",
           "With csf-mailbox-hbm: the most positions a mailbox stream's row "
           "request precedes its landing (the HBM round trip at its worst, "
           "80 host cycles, the decision lead and a margin); each stream "
           "takes less where the schedule leaves its reader instances less "
           "room (all but the tenth with the least), the others on chip. "
           "Its landing slots are pow2(lead + 8), whatever the instances">,
    Option<"csfMailboxHbm", "csf-mailbox-hbm", "bool", "false",
           "Constant-shell fold: early links whose producer instances are "
           "each read by one reader instance (chain self-links aside) kept "
           "in HBM as reader-indexed mailboxes: HBM link streams (link-kinds "
           "hbm's machinery) whose rows are reader rows, written byte-masked "
           "at the producer's pass at the row of the reader its instance "
           "feeds, a row of at most link-hbm-row-bits a stream; each reader "
           "pass's row lands in the stream's fixed landing slots. A link "
           "whose room the schedule does not leave stays on chip">,
    Option<"csfMailboxBuilder", "csf-mailbox-builder", "bool", "false",
           "Constant-shell fold: the links from a producer class to a reader "
           "class whose producer instances are each read by one reader "
           "instance become lanes of one reader-indexed mailbox (a row per "
           "reader instance, a lane per link, written masked at the "
           "producer's pass, read whole at the reader's); links that fan "
           "out, are taken now, forwarded, cross SLR groups, paged, staged "
           "or streamed stay as they are">,
    Option<"csfMailboxes", "csf-mailboxes", "bool", "false",
           "Constant-shell fold (schedule only): links are rows of RAM "
           "mailboxes owned by their reader, one read port each: a link not "
           "taken in its producer's host cycle takes a host cycle more (the "
           "RAM's output register), and a reader instance that reads several "
           "producer instances of one class from rows no lane banking keeps "
           "apart holds its mailbox port that many slots (its passes spaced)">,
    ListOption<"splitLatency", "split-latency", "std::string",
               "Classes (globs; a copy goes by its class's name) whose results "
               "take n host cycles more, as <glob>:<n>: a copy split over SLRs "
               "with its crossings registered (slr-split). Its links are never "
               "taken in its own host cycle and every reader takes them n host "
               "cycles later">,
    Option<"splitLatencyFile", "split-latency-file", "std::string", "\"\"",
           "Per class output, its own split-latency: lines `<class> <output "
           "index> <host cycles>` (foldsim-slr-split crossing=txrx lags=: "
           "each output as late as its own paths through the crossings), "
           "over split-latency">,
    ListOption<"registeredLinks", "registered-links", "std::string",
               "Classes (globs; a copy goes by its class's name) whose links "
               "are never taken in their producer's host cycle: with "
               "zero-latency-links, a reader takes them from its read register. "
               "For a class whose late outputs end a deep path (a stateless "
               "address unit, say) that a zero-latency link would chain into "
               "its reader's logic">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect",
    "circt::comb::CombDialect",
    "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def FAME5 : Pass<"foldsim-fame5", "::mlir::ModuleOp"> {
  let summary = "Thread a flat model's state for FAME-5 simulation";
  let description = [{
    Turns a flat `hw.module`, the model of one class of identical instances,
    into its FAME-5 multithreaded model: one module simulating all `threads`
    instances, one host cycle per thread
    in turn, with each target port a latency-insensitive channel.

    - Every register becomes a memory of one entry per thread, read
      combinationally at the current thread and written on the target clock.
    - Each target port `P` becomes a decoupled channel: an input becomes
      `P_sink_{ready,valid,bits}`, an output `P_source_{ready,valid,bits}`. A
      thread finishes its target cycle once every input is valid and every
      output has fired; outputs that do not depend combinationally on an input
      fire eagerly, with the next cycle's value once the thread has finished.
      An input the model does not read has no channel.
    - On `hostReset`, every thread's channel flags are cleared and its
      registers with a preset value take it, the target's state before its
      first edge: with several threads, on the host cycles after it, one
      thread each, from thread 0; no thread takes or offers a token until
      then, so a reset of one host cycle is enough. A register with a preset
      value is written on the host clock, on the target clock's edges, and,
      for one thread, keeps its preset value from the FPGA's configuration.
    - The target clock is `hostClock` through a `ClockGate` the platform
      provides (`hw.module.extern @ClockGate(in %I, in %CE, out O)`),
      enabled when the current thread finishes; or, with `clock-enable`, the
      host clock itself, every target register and memory port enabled then.

    The module must be flat, with one clock input, and registers without
    asynchronous reset. A model of one instance keeps its state in registers;
    its target clock may come in on a channel (`clock-channel`), from a
    platform that gates target clocks itself: then a cycle whose edge is not
    enabled has no tokens, and the first token only says which inputs the
    first cycle takes.
  }];
  let options = [
    Option<"moduleName", "module", "std::string", "",
           "The model to thread">,
    Option<"threads", "threads", "unsigned", "0",
           "The number of instances the model simulates">,
    Option<"threadedName", "threaded-name", "std::string", "",
           "The name of the threaded module (default: the model's name with "
           "`_threaded_<name>`)">,
    ListOption<"portSlices", "port-slices", "std::string",
               "Ports split into channels of some of their bits, as "
               "<port>:<hi>:<lo>; a channel is named <port>_<hi>_<lo>_, or "
               "<port>_<hi>_ for one bit">,
    ListOption<"channelFields", "channel-fields", "std::string",
               "Ports carried together as the fields of one channel, as "
               "<channel>.<field>=<port>, first field first; each field has "
               "its bits port <channel>_{sink,source}_<field>">,
    Option<"clockChannel", "clock-channel", "std::string", "",
           "For a model of one instance: the channel its target clock comes "
           "in on, whose tokens say whether each cycle's edge is enabled">,
    Option<"clockEnable", "clock-enable", "bool", "false",
           "Write the target state on the host clock when the thread "
           "finishes, rather than on a gated target clock">,
    Option<"threadIndex", "thread-index", "bool", "false",
           "Output the current thread on a `threadIdx` port">,
    Option<"regionLoads", "region-loads", "unsigned", "0",
           "With `clock-enable` and several threads: split the thread state "
           "and memories into regions of at most this many loads (bits of "
           "state read and written per thread), each with its own registered "
           "copies of the thread index and of the target edge; writes land a "
           "host cycle after the edge. 0: one control for the whole model">,
    Option<"registeredState", "registered-state", "bool", "false",
           "With `clock-enable`: read the thread state a host cycle ahead into "
           "registers, the next thread chosen a host cycle earlier and never "
           "the one after the current, writes landing a cycle late and "
           "forwarded">,
    Option<"commitSelect", "commit-select", "bool", "false",
           "With `clock-enable` and one thread: commit the state by select, "
           "its candidate and enable registered every host cycle, rather than "
           "with the target edge as each register's enable">,
    Option<"stateStages", "state-stages", "unsigned", "1",
           "With `registered-state` and at least three threads: host cycles "
           "from a thread's edge to its state's write (1 or 2); with 2 the "
           "extra stage is for synthesis to retime into the logic that "
           "computes the next state, and the next thread but one is never "
           "one that finishes now">,
    Option<"stagedRamWrites", "staged-ram-writes", "bool", "false",
           "With regions: write a memory with a registered read a host cycle "
           "after the edge too, address, data, mask and enable registered; "
           "its read reads on every host cycle with the target's enable, and "
           "where the memory reads new data under a write it takes the staged "
           "write's data when the edge wrote its address">,
    Option<"pipelineMultipliers", "pipeline-multipliers", "bool", "false",
           "With `registered-state` and `state-stages=2`: a thread state whose "
           "next value is computed by a multiplier takes its first stage at "
           "that value's inputs (ports, registers, memory reads, each "
           "registered once) and computes it on the next host cycle, rather "
           "than registering the product: the stage synthesis cannot retime "
           "into a DSP">,
    Option<"compactStaging", "compact-staging", "bool", "false",
           "With regions: locate each staging register at the state it "
           "stages rather than at the whole model, and give staged write "
           "enables no preset value (the edge's copy is zero until its first "
           "edge); on large models the merged locations of the presets grow "
           "the Verilog tenfold">,
    Option<"foldPipelines", "fold-pipelines", "bool", "false",
           "With `clock-enable` and two threads or more: simulate each "
           "fixed-latency pipeline (see `foldsim-find-pipelines`) by one "
           "unthreaded copy on the host clock, fed by the current thread, "
           "and a per-thread store of its results read at the thread's "
           "count of enabled edges, rather than by threading its registers. "
           "A black box with a pipeline contract is simulated this way, by "
           "an instance of itself">,
    Option<"idleSlots", "idle-slots", "bool", "false",
           "With `registered-state`, picked in turn, and too few threads for "
           "a thread's write to land before its state is read ahead again "
           "(fewer than three, four with two state stages): follow each "
           "thread's host cycle with idle ones, which finish nothing and "
           "take or offer no token, rather than forwarding the write to the "
           "read ahead -- a select per state bit">,
    Option<"pipelineDepth", "pipeline-depth", "unsigned", "0",
           "With `registered-state` and `state-stages=2`: a thread state whose "
           "next value's cone is deeper than this many logic levels takes its "
           "first stage inside the cone, where neither host cycle computes "
           "more than this many levels if it can and the fewest bits are "
           "registered, and computes the rest on the next host cycle rather "
           "than registering the next value; 0 does not">,
    Option<"unreverseAddresses", "unreverse-addresses", "bool", "false",
           "A memory whose every port takes as its address the index's "
           "complement (its last row minus the index, as an array declared "
           "[0:N-1] imports) or a constant is addressed by the index (the "
           "constant's complement) instead: its rows reversed, which no port "
           "can tell -- a threaded memory has no initial contents -- and no "
           "subtraction on its address paths">,
    Option<"readPortDepth", "read-port-depth", "unsigned", "0",
           "With `clock-enable`: a registered read of a memory takes the "
           "values on registers alone that its address or enable computes "
           "-- from the port down, the first at least this many estimated "
           "logic levels deep and wider than a LUT's inputs -- from registers "
           "computing them a host cycle ahead, from the registers' next "
           "values (with registered state, the next thread's state as it is "
           "read ahead): the port sees the same values on the same host "
           "cycles, and its own host cycle computes only the rest, from the "
           "inputs and other values it reads. 0 does not">,
    Option<"memoryLoads", "memory-loads", "unsigned", "0",
           "With `region-loads`: split a memory or thread state of more than "
           "this many loads (bits, times its depth in 32-entry LUTs) by bits "
           "into memories of at most that many, in whole mask bits, each in "
           "a region of its own with its own staging and thread index, the "
           "ports no region controls with copies of what drives their "
           "address and enable last: no one register drives the address and "
           "enable pins of thousands of LUTs. 0: no split">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect",
    "circt::comb::CombDialect",
    "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def BlackBoxes : Pass<"foldsim-black-boxes", "::mlir::ModuleOp"> {
  let summary = "Make the modules declared black boxes external";
  let description = [{
    Replaces each module with the `black_box` Verilog attribute, a
    declaration of its ports for a core the synthesis flow provides (its
    contents empty or a stand-in), by an `hw.module.extern` of the same ports
    and attributes: flattening keeps its instances, and `foldsim-fame5` folds
    them by their pipeline contract.
  }];
  let dependentDialects = ["circt::hw::HWDialect"];
}

def Sort : Pass<"foldsim-sort"> {
  let summary = "Sort graph regions topologically, in linear time";
  let description = [{
    Orders the ops of each block of a region without SSA dominance as
    `topological-sort` does -- the same order -- in O((n + e) log n) rather
    than a scan of the block per register loop.
  }];
}

def SplitWiredOutputs : Pass<"foldsim-split-wired-outputs", "::mlir::ModuleOp"> {
  let summary = "An output put together by wiring from several values: a "
                "port a field (FoldScout)";
  let description = [{
    FoldScout, before foldsim-extract-models. Each named output port whose
    bits are, through wiring alone (concat, extract, bitcast, wire, struct
    and array fields at constant places), runs of consecutive bits of
    several values (a word of a class's results, an array of packed structs
    whose fields are other ports) is replaced by one port per run, a field,
    counted from the port's low bit (`<port>_<k>`); a port of struct type
    (a class's output its holder's netlist takes apart by wiring) is cut
    into its leaf fields by name (`<port>_<field>`). Every instance of the
    module is rebuilt with the old value put back together from the new
    results. `structs`: every port of struct type of the modules named,
    an input too (each instance gives the leaf fields of the value it gave;
    the module puts the struct together of them): a record between two
    models is then a port a field at every value, where one word's fields
    are placed by the model that makes it and found by the one that reads
    it. No logic changes. Such a word is wiring in the netlist, fixed
    at the largest value; where its fields' widths follow a parameter at
    different rates their offsets move, and field by field each is a port
    whose width alone follows it. Prints `split-wired-outputs: <module>
    <port> <fields>`.
  }];
  let options = [
    Option<"ports", "ports", "std::string", "\"\"",
           "The output ports (MODULE:PORT, comma-separated)">,
    Option<"structs", "structs", "std::string", "\"\"",
           "Modules (comma-separated) whose every port of struct type, input "
           "or output, is cut into its leaf fields by name">
  ];
}

def PortsLike : Pass<"foldsim-ports-like", "::mlir::ModuleOp"> {
  let summary = "Every module at the ports it has in another file (FoldScout)";
  let description = [{
    FoldScout's check of a rewrite that runs before its per-value checks
    (PortsLike.cpp): a module whose ports are not those of the module of its
    name in `like` is given those ports back. A port of `like` that the
    module has as several integer ports in its place (`<port>_...`, in the
    ports' order, their bits the port's) is put together of them at every
    instance and taken apart again inside the module, by the port's type
    alone (a struct's fields in order, an array's elements from element 0, a
    word's pieces from its low bit; a word that is an element or a field from
    its high bit). The two steps are one plan read both ways, so the design
    is the same; the modules are then compared with `like`'s one by one
    (foldsim-same-model, foldsim-equiv). Fails where a module's ports cannot
    be paired so.
  }];
  let options = [
    Option<"like", "like", "std::string", "\"\"",
           "The file whose modules' ports are given back">
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def StatesLike : Pass<"foldsim-states-like", "::mlir::ModuleOp"> {
  let summary = "A state held in pieces in another file, in those pieces here (FoldScout)";
  let description = [{
    FoldScout's check of the form its per-value checks bring a value's own
    models to (PortsLike.cpp): a register or a memory that the module of the
    same name in `like` holds as several -- an element an array register
    (`<name>[i]`), a field a record (`<name>.<field>`), a piece a word from
    its low bit (`<name>__w<i>`), at any depth -- is made those here, each
    piece's next, reset and starting value (a memory's written data) the
    piece of the whole's and the whole read as the pieces put together: one
    plan from the state's type and the pieces' names, read both ways, so the
    module is the same. The two modules' states then pair by name
    (foldsim-equiv). A state whose pieces `like` has not all of stays whole.
    `above`: a word that `like` holds with fewer bits is cut there, the bits
    above a state of their own (`<name>:above`, given its complement) --
    for a state narrowed to the bits that are read, whose bits above are not
    zero but read by nothing: foldsim-equiv has them a state of one module
    alone, on which nothing compared may depend whatever it holds.
  }];
  let options = [
    Option<"like", "like", "std::string", "\"\"",
           "The file whose modules hold the states in pieces">,
    ListOption<"above", "above", "std::string",
               "States (by name) that `like` holds with fewer bits: here those "
               "bits under the name and the bits above them a state of their "
               "own, `<name>:above`">
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def PadArrayReads : Pass<"foldsim-pad-array-reads", "::mlir::ModuleOp"> {
  let summary = "An array read past its length reads zeros (FoldScout)";
  let description = [{
    FoldScout's check of a value's models against the form they are compared
    in (PortsLike.cpp): an array read at an index that can pass its length
    (a length that is no power of two) is made the next power of two long
    with zeros. The design leaves such a read undefined; zeros are what the
    packed form reads there (foldsim-pack-arrays). Warns of each: what is
    shown then holds while no index passes its array.
  }];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def MuxFields : Pass<"foldsim-mux-fields", "::mlir::ModuleOp"> {
  let summary = "A select of words put together of fields: the fields' selects (FoldScout)";
  let description = [{
    Part of the normal form two modules are compared in by what they compute
    (PortsLike.cpp, before foldsim-equiv): a select of which an operand is a
    concatenation is the concatenation of the selects of its parts, and a
    part read out of a select, a concatenation or a part is the select of
    the parts, or the operands it covers; a part of bitwise logic is the
    logic of the parts, the low bits of a sum, a difference or a product
    those of its operands' low bits. Bit by bit the same value; a word
    carried whole in one module and a field at a time in the other then has
    one form in both.
  }];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def KeyedStarts : Pass<"foldsim-keyed-starts", "::mlir::ModuleOp"> {
  let summary = "foldsim-fold-static's first step alone: first values that follow a key (FoldScout)";
  let description = [{
    FoldScout's check of a rewrite that runs after its per-value checks
    (PortsLike.cpp): the step of foldsim-fold-static that rewrites the
    models before anything is scheduled (RuntimeStarts.cpp: an early output
    whose first value follows a run-time key is written XOR that value and
    read XORed back), run alone on the models the fold is given, with the
    fold's `runtime-inputs`. The design it leaves is then shown the design
    it was given at every key (foldsim-read-keys, foldsim-equiv); the fold
    runs the same step on the same models.
  }];
  let options = [
    ListOption<"inputs", "inputs", "std::string",
               "The fold's runtime-inputs entries">
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect", "circt::sv::SVDialect"];
}

def ReadKeys : Pass<"foldsim-read-keys", "::mlir::ModuleOp"> {
  let summary = "Each run-time input listed by a key read from its table, the key an input (FoldScout)";
  let description = [{
    FoldScout's check of a rewrite that runs after its per-value checks
    (PortsLike.cpp). A model's input listed on a port with a table
    (`<input>[=<port>]@<key>=<value>/...`: the model's own
    `foldsim.runtime_inputs` and the entries of `inputs`, as
    foldsim-fold-static reads them) is, in the simulator, the value its
    table lists for the key the port carries, in every instance. Here the
    design says so itself: each such input is read from its table by the
    port's value, and the port is an input of the model and of every module
    that holds it, up to the top (one input a port, of the bits its largest
    key takes; a value that is no key reads as the first key listed). Two
    designs so written that compute the same (foldsim-equiv) are the same
    design at every combination of keys. Fails where two tables of one
    port list other keys, or a module has a port of that name already.
  }];
  let options = [
    ListOption<"inputs", "inputs", "std::string",
               "runtime-inputs entries beside the models' own">
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect", "circt::sv::SVDialect"];
}

def OpenInstances : Pass<"foldsim-open-instances", "::mlir::ModuleOp"> {
  let summary = "Every instance taken out, its ports the holder's (FoldScout)";
  let description = [{
    FoldScout's check of a design module by module (PortsLike.cpp): every
    instance is taken out of the module that holds it, its results inputs of
    that module and its operands outputs, named `<instance>:<module>.<port>`.
    Two modules that compute the same with their instances open compute the
    same with any module in the instances' place; the instantiated modules
    are compared on their own. Fails where two such ports have one name.
  }];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def SplitWords : Pass<"foldsim-split-words", "::mlir::ModuleOp"> {
  let summary = "A carried word as the fields it is put together of (FoldScout)";
  let description = [{
    FoldScout's run-time widths, beside foldsim-pack-arrays (SplitWords.cpp).
    A word that the model only carries -- through muxes, reads of an array of
    words at an index, registers and memories -- is rebuilt a field at a
    time, its fields cut at the boundaries of the concatenations that enter
    it: a register a field (`<name>__w<i>`), a memory a field. A field's bits
    then start at 0 at every value of a parameter (where a field grows no
    other moves, so foldsim-generalize-sizes needs no shift by a run-time
    amount to place or find it). Bit for bit the same design. Within
    foldsim-generalize-sizes only a network with the same registers,
    memories and number of fields at every value is split, and only a field
    nothing reads at any value is taken out. A network no
    concatenation cuts, or with no state, and a memory with a mask of more
    than a bit, an initial content or a read-write port are left as they
    are. What a generalization is checked against at each value is that
    value's model split alike.
  }];
  let options = [
    Option<"modelName", "model", "std::string", "", "The model">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::comb::CombDialect",
                           "circt::seq::SeqDialect"];
}

def WidenPorts : Pass<"foldsim-widen-ports", "::mlir::ModuleOp"> {
  let summary = "A port of more bits at another value of a parameter than "
                "at the largest: the most bits, along its whole link "
                "(FoldScout)";
  let description = [{
    FoldScout, on the largest design before foldsim-generalize-sizes. Each
    named port (an integer) is given the bits named, more than its own: a
    port whose width falls as the parameter grows (a word address of a
    channel that holds more lanes) is, in the one simulator, the widest of
    the values listed. The width goes along the link: through netlists (an
    instance's argument or result wired straight to another instance, to the
    netlist's own port, or a constant) every port on it is widened alike. A
    module with logic of its own reads the low bits it had (an extract) of
    a widened input, named in its attribute `foldsim.widened_inputs`
    (`<port>=<bits it had>`), and gives a widened output zero-extended: the
    same design at the largest value, bit for bit. foldsim-generalize-sizes
    then takes the base's read of such an input as the input, the widest as
    its relation asks. Refused by name: a port of the design's root, a port
    not of bits, and a link through wiring that is not a straight
    connection (a concat or extract in a netlist). Prints `widen-ports:
    <module> <port> <bits> -> <bits>`.
  }];
  let options = [
    Option<"ports", "ports", "std::string", "\"\"",
           "The ports and their bits (MODULE:PORT=BITS, comma-separated)">
  ];
}

def ModelWiring : Pass<"foldsim-model-wiring", "::mlir::ModuleOp"> {
  let summary = "A netlist's wiring into instance inputs moved into its "
                "module's model (FoldScout)";
  let description = [{
    FoldScout, after foldsim-extract-models. Wiring from a module's ports
    and instances into an instance's input that is not the same at every
    value of a parameter (a field of $clog2(N) bits padded into a lane's
    input; a value that is the model's output at one value and plain wiring
    at another) has no place in the netlist the count check holds against
    the largest design's: `inputs` names such inputs, and each becomes an
    output `<instance>_<port>` of `<module>_model`, made there from the
    model's own values, the inputs it has, and new inputs named for their
    source. Prints `model-wiring: <module> <instance> <port>` for each.
  }];
  let options = [
    Option<"inputs", "inputs", "std::string", "\"\"",
           "`<module>:<class>:<port>,...`: in <module>, the input <port> of "
           "every instance of <class>">,
    Option<"reader", "reader", "bool", "false",
           "The wiring made in the reader where the instance is the only one "
           "of its module: the module takes the wiring's sources as inputs "
           "of its own in place of the port and makes the value itself (a "
           "netlist as its own wiring, passed on to the instances that read "
           "it), so that the link is producer to reader with no pass of the "
           "holder's model between; the holder's model otherwise">
  ];
  let dependentDialects = ["circt::comb::CombDialect", "circt::hw::HWDialect"];
}

def LaneScan : Pass<"foldsim-lane-scan", "::mlir::ModuleOp"> {
  let summary = "Fold an unfolded parent's per-child glue into a lane cell "
                "class and its reductions into scans";
  let description = [{
    In the flat `module` (the unfolded parent of the classes), the instances
    of one module, at least `min-lanes` of them (the modules of `lanes`, all
    if empty), are lanes. Values computed per lane, isomorphic across the
    lanes (packs, SLP-style: per-lane ops, packed lane vectors whose bits j
    are lane j's, registers over them), move into a generated module
    `<module>_lane_<lane module>`, one instance per lane: a class to fold.
    Reductions across the lanes become zero-latency chains through those
    instances, the parent reading the chain's end: XOR / OR / AND / ADD over
    a pack (ac), AND / OR / XOR of a packed lane vector (icmp against all
    ones or zero, parity: vec), priority mux chains in lane order (prio),
    hw.array_get of a pack at a parent index (select), a bit of a packed lane
    vector at a parent index (bitsel), and comb.add of a packed lane vector
    and a constant or a vector of the same layout (carry). Lane-varying
    constants and slices of parent values are per-lane inputs of the cell;
    moved values the parent still reads are cell outputs. Prints a line per
    lane group: `lane-scan: cell <name>`, and the packs, scans and per-lane
    ports. Exact: the same operators on the same operands in the same target
    cycle.
  }];
  let options = [
    Option<"module", "module", "std::string", "\"\"",
           "The unfolded parent (flat but for its class instances)">,
    ListOption<"lanes", "lanes", "std::string",
               "The lane modules (all modules with min-lanes instances if "
               "empty)">,
    Option<"minLanes", "min-lanes", "unsigned", "4",
           "The fewest instances of a module that make lanes">,
    Option<"dryRun", "dry-run", "bool", "false",
           "Report what would move; change nothing">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect",
    "circt::comb::CombDialect",
    "circt::seq::SeqDialect"
  ];
}

def GeneralizeSizes : Pass<"foldsim-generalize-sizes", "::mlir::ModuleOp"> {
  let summary = "One model for a range of a size parameter, its constants "
                "run-time inputs";
  let description = [{
    FoldScout's run-time sizes. Given a model as the design elaborates it at
    several values of a parameter that sizes it (a queue's depth, a table's
    entries: this module's at `value`, the others' in `variants`), rewrites
    it as one model for all of them: the elaborations walked together from
    the outputs (they are the same logic up to constants and widths that
    follow the parameter, or the pass refuses with the value and the two
    operations that differ), each node built at its widest, a narrower
    value zero-extended, a wrapping operation masked, a field whose boundary
    moves taken by a shift, each memory at its most rows and bits. The
    constants that follow the parameter become inputs of the model
    (`<param>_k<n>`), listed with their value at each value of the parameter
    in the model's attribute `foldsim.runtime_inputs`, which
    foldsim-fold-static feeds from the simulator's input `port`
    (`param_<param>`); the model's instances tie them to this value's. See
    GeneralizeSizes.cpp for the relation kept (every node the narrow value
    zero-extended) and each operation's rule. Not a proof: check each value
    with foldsim-bind-sizes, foldsim-narrow-widths and foldsim-same-model.

    Writes to `report` a JSON object: the inputs (name, bits, values), and
    what moves (registers' bits, memories' depth and bits, masks, shifts).
  }];
  let options = [
    Option<"modelName", "model", "std::string", "", "The model">,
    Option<"param", "param", "std::string", "", "The parameter's name">,
    Option<"value", "value", "uint64_t", "0",
           "The parameter's value in this module">,
    ListOption<"variants", "variants", "std::string",
               "The other elaborations, as <value>=<file> (the models as "
               "`foldsim --models-only` writes them)">,
    Option<"port", "port", "std::string", "",
           "The simulator's input (param_<param> by default)">,
    ListOption<"ports", "ports", "std::string",
               "Ports of the model that have another name at another value, "
               "as <value>:<port>=<its name there> (the model of a netlist "
               "that holds counted instances names its ports for them; two "
               "ports may be one there). A port's bits may follow the "
               "parameter: the model's are this value's, which must be the "
               "most">,
    ListOption<"absent", "absent", "std::string",
               "With `select`: ports of the model that the elaboration at a "
               "value does not have, as <value>:<port> (a lane's port that "
               "the count leaves out there): no entry at that value, so that "
               "what reads such an input is gated off there (checked by "
               "fit-ports' `left`, which refuses a bound model that still "
               "reads it) and such an output is no one's there">,
    ListOption<"extra", "extra", "std::string",
               "More values of the parameter for the inputs' lists, as "
               "<value>:<input>=<number> (every input at each): values at "
               "which the model was not generalized from an elaboration, "
               "for the check to try before a simulator takes them">,
    Option<"report", "report", "std::string", "", "A file to write to">,
    Option<"select", "select", "bool", "false",
           "Run-time widths: where the elaborations are not the same logic "
           "at a place (a field of $clog2(N) bits that the import folds its "
           "own way at each width, a reduction over N terms), the values are "
           "split into classes of one shape there, each class's logic is "
           "generalized on its own and a run-time flag selects the value's "
           "(the classes' logic meets again at the state and the inputs, "
           "which are one at every value); arrays of bits are packed into "
           "words first (foldsim-pack-arrays), an array whose length follows "
           "the parameter being a word whose bits do; a signed compare or "
           "shift of bits that follow the parameter is made at the widest, "
           "its operands sign-extended from a run-time bit">,
    Option<"layout", "layout", "bool", "false",
           "With `select`: words whose fields move with the parameter kept "
           "spread, each field at one place of the model's word at every "
           "value where its readers and writers allow (a whole-word "
           "analysis, on a dry run of the walk), in place of low-packed: "
           "put together, stored, switched and taken apart as wiring">,
    Option<"indexed", "indexed-reads", "bool", "true",
           "Reads by a run-time index built one-hot made indexed selects "
           "(as foldsim-indexed-reads); false: left one-hot, the form the "
           "check compares with each value's elaboration by text">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def PackArrays : Pass<"foldsim-pack-arrays", "::mlir::ModuleOp"> {
  let summary = "A model's arrays of bits as words";
  let description = [{
    FoldScout's run-time widths (GeneralizeSizes.cpp, `select`): every
    aggregate value of the model (an array; a packed struct, its fields
    `<name>.<field>`; a union is its bits, a member read at its offset) as
    its list of elements, and as an integer of the
    same bits (element 0 lowest, as a bitcast has it) where something reads
    it as bits: an array register of bits (at any depth of arrays) a
    register an element, named `<name>[i]` (`<name>[i][j]`), an element read
    or written at a constant index that element, at a run-time index each
    element where the index equals its number (an OR of the reads, a mux a
    write), a mux of arrays a mux an element. (So an element keeps its place
    where the elements' bits follow a parameter: no shift by a run-time
    offset to reach it.) An array or a struct on the model's port is a word
    of its bits (each instance of the model casts at its ports: a bitcast),
    so that an entry or a field whose bits follow a parameter is bits as an
    integer port's are; one on an instance or an operation the pass does not
    know stays as it is behind a bitcast.
    An index past the array's length reads zeros and writes nothing (it is
    undefined in the design). What the generalization is checked against at
    each value is that value's model packed alike, and its carried words
    split as the generalization's were (`like`, foldsim-split-words: the
    words listed on that model, `foldsim.split_words`).
  }];
  let options = [
    Option<"modelName", "model", "std::string", "", "The model">,
    Option<"like", "like", "std::string", "\"\"",
           "The generalized models (a file): the model's carried words are "
           "split as its model's there were">,
      Option<"fields", "fields", "bool", "false",
           "Keep the fields that nothing reads (which `like`'s models took "
           "out): every piece of each split word, for foldsim-states-like">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::comb::CombDialect",
                           "circt::seq::SeqDialect", "circt::sv::SVDialect"];
}

def BindSizes : Pass<"foldsim-bind-sizes", "::mlir::ModuleOp"> {
  let summary = "A generalized model at one value of its size parameter";
  let description = [{
    FoldScout's check of a size parameter, first step: the model that
    foldsim-generalize-sizes made, with each run-time input replaced by its
    constant at `value` and taken off the model's ports and its instances.
    With `inputs`, the inputs named are tied to the values given instead
    (any model: a bound the design takes on an input, at one of its values).
  }];
  let options = [
    Option<"modelName", "model", "std::string", "", "The model">,
    Option<"value", "value", "uint64_t", "0", "The parameter's value">,
    ListOption<"inputs", "inputs", "std::string",
               "Instead of the model's run-time inputs: inputs of it to tie, "
               "as <input>=<value> (for the check of a bound the design "
               "takes on an input)">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::sv::SVDialect"];
}

def IndexedReads : Pass<"foldsim-indexed-reads", "::mlir::ModuleOp"> {
  let summary = "A read by a run-time index built one-hot, an indexed select";
  let description = [{
    FoldScout, after the check of a model generalized with
    `indexed-reads=false`: in the model `model`, an OR of terms
    `mux(g AND x == c, d, 0)` over one index x and distinct constants c is
    the element at x of an array of the entries `mux(g, d, 0)`, zeros
    elsewhere (foldsim-generalize-sizes' indexedReads). foldsim-one-hot-reads
    takes it back, for the check that the two are the same model.
  }];
  let options = [
    Option<"modelName", "model", "std::string", "", "The model">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::comb::CombDialect", "circt::sv::SVDialect"];
}

def OneHotReads : Pass<"foldsim-one-hot-reads", "::mlir::ModuleOp"> {
  let summary = "An element picked by a run-time index, read one-hot";
  let description = [{
    In the model `model`, each `hw.array_get` at x of an `hw.array_create`
    of bits is the OR over its nonzero entries c of `mux(x == c, e_c, 0)` --
    an entry `mux(g, d, 0)` as `mux(g AND x == c, d, 0)` -- and
    `mux(x's high bits == 0, array_get(create, x's low bits), 0)` the same at
    the whole x. Each step is the definition of the pick; after
    foldsim-indexed-reads, the model compared by text with the one before.
  }];
  let options = [
    Option<"modelName", "model", "std::string", "", "The model">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::comb::CombDialect", "circt::sv::SVDialect"];
}

def MapInput : Pass<"foldsim-map-input", "::mlir::ModuleOp"> {
  let summary = "A constant of each instance that follows a parameter, mapped";
  let description = [{
    FoldScout's run-time form of an input that the netlist ties to a constant
    of each instance, and to another at another value of a parameter (an
    identifier computed from a count; GeneralizeSizes.cpp). The instances
    stay tied to the largest value's constants. The model reads `input`
    through a map from those to the value's: a choice, by the constant the
    instance is tied to, among new inputs `<input>_at<constant>`, one for
    each constant in `values`, each a run-time input listed by the
    parameter's value on the simulator's input `port`
    (`foldsim.runtime_inputs`, with the model's others). A constant of no
    entry is read as it is. That each instance a value keeps is tied there
    to what its entry lists is the caller's check (foldscout's, on the
    netlists it elaborates).
  }];
  let options = [
    Option<"modelName", "model", "std::string", "", "The model">,
    Option<"input", "input", "std::string", "", "Its input">,
    Option<"port", "port", "std::string", "",
           "The simulator's input that carries the parameter's value">,
    ListOption<"values", "values", "std::string",
               "<constant at the largest value>@<key>=<value>/...: what the "
               "input is, at each value of the parameter, in the instances "
               "tied to <constant> at the largest; the same keys, in the "
               "same order, in every entry (the largest first)">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::comb::CombDialect", "circt::sv::SVDialect"];
}

def UnionAlternatives : Pass<"foldsim-union-alternatives", "::mlir::ModuleOp"> {
  let summary = "One design for every value of an enable, the value a run-time input";
  let description = [{
    FoldScout's run-time enables (UnionAlternatives.cpp). A parameter that
    flips a generate condition (a unit present or absent, another body,
    other ports) is not a bound: each value is another circuit. Given the
    design flat but for its classes (`foldsim`'s flat.mlir) at several
    values of `param` (this module's at `value`, the others' in
    `variants`), builds one design that is each of them when an input
    selects its value. A module the same at every value it is in, whose
    classes are too, stays one. Any other module becomes one module whose
    ports are those of every value (a port of one name has one type) and
    an input `foldscout_<param>`, the selected value: the bodies of every
    value side by side, each output the one of the selected value. Its
    class instances of one name and module at several values are one
    instance, each input the selected value's drive; any other is an
    instance of its own value, renamed `<name>__<param>_<values>`. The
    top's ports must be the same at every value; it takes the selected
    value from a module `foldscout_sel_<param>` of one instance, its input
    tied to `value`, which the fold feeds from the simulator's input
    `param_<param>` (runtime-inputs). With the input at a value v the
    design is the one elaborated at v, plus logic whose results only
    another value's outputs read; foldsim-bind-alternative checks that.

    Writes to `report` a JSON object: each module, shared or united, the
    values it is in, and its instances.
  }];
  let options = [
    Option<"param", "param", "std::string", "", "The parameter's name">,
    Option<"value", "value", "uint64_t", "0",
           "The parameter's value in this module">,
    ListOption<"variants", "variants", "std::string",
               "The other values' designs, as <value>=<file> (the flat.mlir "
               "`foldsim` writes)">,
    Option<"topName", "top", "std::string", "", "The top module">,
    Option<"report", "report", "std::string", "", "A file to write to">,
    ListOption<"follow", "follow", "std::string",
               "FoldScout, an enable beside a count: what the union of the "
               "count's largest value made, kept at this value: each module "
               "it united (<name>) united here too, though the same at every "
               "value here, and each it split (<name>__<param>_<values>) "
               "split so here, though its ports agree here -- so that the "
               "united design at any value of the count is the largest's "
               "with instances left out">,
    Option<"followState", "follow-state", "std::string", "",
           "FoldScout, an enable beside a count: the report of the union at "
           "the count's largest value. State of one name that the values "
           "did not all share there (its `apart`: a memory whose words have "
           "other bits at some values there) is shared here as it was "
           "there and no further, though the values' agree here">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def UnionSchedules : Pass<"foldsim-union-schedules", "::mlir::ModuleOp"> {
  let summary = "One simulator of every value of an enable, each value scheduled on its own";
  let description = [{
    FOLDSCOUT_MULTISCHED (separate schedules for run-time enables, an extension of
    FoldScout; UnionAlternatives.cpp). Given the simulators that
    foldsim-fold-static built with `enable-schedule` at each value of a
    run-time enable (this module's at `value`, the others' in `variants`),
    each exact at its value only and scheduled as that value alone needs,
    builds one simulator that is each of them when its input `port` (the
    enable's run-time input, `param_<param>`, a key a value) selects it:
    as foldsim-union-alternatives unites a design's values, with the
    simulator `sim` as the top. A module the same at every value (a class
    copy whose model and schedule agree) stays one, its instances shared,
    each input the selected value's drive; any other is united, the values'
    registers and memories of one name shared; each value's sequencer and
    links side by side in the simulator, its outputs the selected value's
    (an output of other widths at other values zero-extended). A switch of
    value is made in reset (hostReset), as the enable's is.

    One sequencer: the values' sequencers and link control are one state. Registers of one name are
    one wherever their clock and reset signal agree, whatever their presets
    (a run starts in reset), the sharing repeated until the values' reset
    replicas are one too; then registers of one function at disjoint values
    are one, and a select between values of two like operations is a select
    of their differing operands (a table read at (value, position) in place
    of each value's table and a select of the results).
  }];
  let options = [
    Option<"param", "param", "std::string", "", "The parameter's name">,
    Option<"value", "value", "uint64_t", "0",
           "The key of the value of this module's simulator">,
    ListOption<"variants", "variants", "std::string",
               "The other values' simulators, as <key>=<file>">,
    Option<"sim", "sim", "std::string", "\"foldsim_sim\"", "The simulator module">,
    Option<"port", "port", "std::string", "",
           "The simulator's input that selects the value (its keys)">,
    Option<"select", "select", "std::string", "",
           "Schedules a group of keys (foldsim-fold-static `schedule-keys`): "
           "the values are groups of the keys of `port`, as "
           "<key>=<value>/...: the value selected is the one listed for the "
           "port's key (a key not listed: this module's)">,
    Option<"report", "report", "std::string", "", "A file to write to">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def BindAlternative : Pass<"foldsim-bind-alternative", "::mlir::ModuleOp"> {
  let summary = "The design foldsim-union-alternatives made, at one value";
  let description = [{
    FoldScout's check of an enable: the united design with its selected
    value `value` a constant, each instance and port of another value taken
    off (what read them is the other values' logic, which the canonicalizer
    and foldsim-remove-dead-state then remove; a placeholder that no
    canonicalization removes stands for them meanwhile, so a read that
    survives shows), the instances' names restored, the modules of no
    instance at `value` and the selector removed. With `strip-syms`, every
    inner symbol, every wire and every name but an instance's is dropped (in both designs
    compared: the united design renames symbols two values share, and the
    canonicalizer may keep a value under another body's name). After the
    canonicalizer, the result must print as the design elaborated at `value`
    does.
  }];
  let options = [
    Option<"param", "param", "std::string", "", "The parameter's name">,
    Option<"value", "value", "uint64_t", "0", "The value">,
    Option<"stripSyms", "strip-syms", "bool", "false", "Drop inner symbols and names">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def ReconfigRegion : Pass<"foldsim-reconfig-region", "::mlir::ModuleOp"> {
  let summary = "A class's copy as a reconfigurable region: the static part, or one backend's region";
  let description = [{
    FOLDSCOUT_PR (ReconfigRegion.cpp): on the simulator of a run-time
    enable whose values are a class's backends (one interface, any body),
    cut at the class's copy module `module`, whose input `input`
    (`foldscout_<param>`) selects the backend. keep=static: the copy module
    an external module (the part that stays on the FPGA for every backend);
    keep=all: the same with the union's copy kept; both give the copy an
    output `foldscout_rm` (its select) and hold `<port>_unlisted` high, so no
    frame starts, while a copy's `foldscout_rm` differs from the
    simulator's input `port`. keep=region: the copy module alone, its select
    the constant `value` and `foldscout_rm` that constant (run the
    canonicalizer and foldsim-remove-dead-state after it): one backend's
    region, of the same ports and host-cycle timing as every other's.
  }];
  let options = [
    Option<"moduleName", "module", "std::string", "", "The class's copy module (<class>_static)">,
    Option<"input", "input", "std::string", "", "The copy's select input (foldscout_<param>)">,
    Option<"port", "port", "std::string", "", "The simulator's input of the enable (param_<param>)">,
    Option<"keep", "keep", "std::string", "\"static\"", "static, all or region">,
    Option<"value", "value", "int64_t", "0", "keep=region: the backend's value">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect", "circt::sv::SVDialect"];
}

def PadInputs : Pass<"foldsim-pad-inputs", "::mlir::ModuleOp"> {
  let summary = "A class's backend given the inputs another backend has and it lacks, unread";
  let description = [{
    FOLDSCOUT_PR (ReconfigRegion.cpp), with --reconfigurable: backends of one
    class whose outputs are the same but whose inputs differ (an input some
    backends have and others lack) become one interface: the module `module`
    gets, last, each input that the module of that name in each file of
    `like` (comma-separated) has and it lacks, of that type; its body reads
    none of them, and each instance of it drives them with zeros. An input
    of one name must have one type, and the outputs must be the same, or the
    pass refuses by name. The module computes what it did: the new inputs
    are read by nothing.
  }];
  let options = [
    Option<"moduleName", "module", "std::string", "", "The class's module">,
    Option<"like", "like", "std::string", "", "The other backends' designs (files, comma-separated)">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::comb::CombDialect", "circt::sv::SVDialect"];
}

def ObserverValues : Pass<"foldsim-observer-values", "::mlir::ModuleOp"> {
  let summary = "An observer of some values of a run-time enable held at zero at the others";
  let description = [{
    FOLDSIM_PROFILE with FoldScout's run-time enables (ObserverValues.cpp),
    on the design united over the values of `param`: an observer register of
    a united module that the designs of some of the module's values have (a
    register of its name in the module of that name in the files of
    `values`, VALUE=FILE comma-separated) and others lack is held at zero
    while one that lacks it is selected (its next and reset values `sel in
    values ? v : 0`). A backend's region (foldsim-reconfig-region
    keep=region) then holds its own observers alone, the others' row fields
    constant zero. `report`: the observers so held and their values (JSON).
  }];
  let options = [
    Option<"param", "param", "std::string", "", "The enable's parameter">,
    Option<"values", "values", "std::string", "", "Each value's design: VALUE=FILE,...">,
    Option<"reportFile", "report", "std::string", "", "Where to write the observers held (JSON)">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::comb::CombDialect", "circt::sv::SVDialect"];
}

def TieSelector : Pass<"foldsim-tie-selector", "::mlir::ModuleOp"> {
  let summary = "The selected value of an enable a run-time input of the models that read it";
  let description = [{
    FoldScout's run-time enables, once the models are cut: the class
    `foldscout_sel_<param>` that foldsim-union-alternatives gives the top's own
    logic the selected value from is taken out; each model input it fed is
    tied to its value in the netlist and listed as a run-time input of that
    model on `param_<param>` (`foldsim.runtime_inputs`). A link from a class
    is read where the class has passed; a run-time input is there from before
    the target's reset, so the logic that selects by it is no later than the
    design's own.
  }];
  let options = [
    Option<"param", "param", "std::string", "", "The parameter's name">,
    Option<"reserve", "reserve", "std::string", "",
           "FOLDSCOUT_PR --reserve-values: values of no backend yet, listed in the key table all the same (comma separated)">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::sv::SVDialect"];
}

def ShareAlternatives : Pass<"foldsim-share-alternatives", "::mlir::ModuleOp"> {
  let summary = "The logic that an enable's values compute alike, built once";
  let description = [{
    FoldScout's run-time enables, after foldsim-union-alternatives
    (ShareAlternatives.cpp). In each module, a select by the selected value of
    `param` (the input `foldscout_<param>`, the selector class's result) of
    two results of the same operation is that operation of its operands'
    selects, `mux(s, op(a..), op(b..)) = op(mux(s, a, b)..)`, an operand both
    sides share taken as it is; and so on down through the operands, to where
    the values' bodies differ. Applied to operations without state, where
    both operations are read by nothing else and the selects at the operands
    cost less than the operation and the select saved. A canonicalization
    after it removes what is no longer read.
  }];
  let options = [
    Option<"param", "param", "std::string", "", "The parameter's name">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::comb::CombDialect"];
}

def NarrowWidths : Pass<"foldsim-narrow-widths", "::mlir::ModuleOp"> {
  let summary = "A model with every value at the bits it needs";
  let description = [{
    FoldScout's check of a size parameter, second step (ValidateSizes.cpp).
    Rewrites model `model` with each value of bits at the fewest that hold
    it and are read: no more than its numbers can take (a forward bound, a
    register's by induction from the state the simulator starts in: 0 or
    its preset) and no more than its readers use (a backward demand from
    the outputs). Registers and memories narrow with them; a memory keeps
    only the rows its addresses reach. The outputs are the same in every
    cycle. With the canonicalizer after it, a generalized model with a
    value's constants bound and the model elaborated at that value come to
    the same circuit, which foldsim-same-model then checks.
  }];
  let options = [
    Option<"modelName", "model", "std::string", "", "The model">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect", "circt::sv::SVDialect"];
}

def Equiv : Pass<"foldsim-equiv", "::mlir::ModuleOp"> {
  let summary = "Check that two flat modules compute the same";
  let description = [{
    FoldScout's check of a design that is not the largest one with instances
    left out by its text (Equiv.cpp): one lane of a lane-scanned parent
    against the design with one instance. `step=build` puts the bodies of
    flat modules `a` and `b` in one module, @foldsim_equiv, over shared
    inputs (the ports by name, each register's state by its name less a
    prefix of `drop`), its outputs each one's outputs and registers' next
    values; after canonicalize and cse, `step=check` passes where each pair
    is one value, or the same value at every assignment of the inputs it
    reads: decided a bit at a time by a solver on the two as and-inverter
    graphs (an assignment at which they differ is computed on both and
    reported), else by cuts or by enumeration (up to `bits` bits); a
    register of one module alone that keeps a constant reset value is that
    constant.
  }];
  let options = [
    Option<"step", "step", "std::string", "\"build\"", "build or check">,
    Option<"a", "a", "std::string", "\"\"", "The first module">,
    Option<"b", "b", "std::string", "\"\"", "The second module">,
    ListOption<"drop", "drop", "std::string",
               "Register name prefixes left out (an inlined instance's)">,
    ListOption<"inside", "inside", "std::string",
               "Instance names left out of a register's name wherever they "
               "are on the way to it (a module's model inlined in the "
               "module: the registers are the module's by name either way)">,
    Option<"ordered", "ordered", "bool", "false",
           "States of one name paired in the order the two write them "
           "(no search for the pairing: for two designs a step apart that "
           "keeps the order)">,
    Option<"zeros", "zeros", "bool", "false",
           "With step=check: a register of one module alone that starts at "
           "zero and keeps zero (by induction from the state the simulator "
           "starts in, with the others so) is zero">,
    Option<"bits", "bits", "unsigned", "20", "Most input bits enumerated">,
    ListOption<"swap", "swap", "std::string",
               "States of one name whose pairing by the order written is "
               "taken the other way round (b's in reverse order)">,
    Option<"list", "list", "bool", "false",
           "Print every difference, a line each (`foldsim-equiv: differ: ...`)">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect"
  ];
}

def SameModel : Pass<"foldsim-same-model", "::mlir::ModuleOp"> {
  let summary = "Check that a model is the one of the same name in a file";
  let description = [{
    FoldScout's check of a size parameter, last step (ValidateSizes.cpp).
    Fails, with the first differences, unless model `model` of this module
    and of the file `with` are the same circuit: the same ports, and from
    the outputs the same operations with the same attributes and types on
    the same operands, the same registers and memories (by name) with the
    same next values and writes. The order operations were built in does
    not matter, nor does a commutative operation's order of operands;
    memories are compared with their depth rounded up to a power of two.
  }];
  let options = [
    Option<"modelName", "model", "std::string", "", "The model">,
    Option<"with", "with", "std::string", "", "The file with the other">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def FitPorts : Pass<"foldsim-fit-ports", "::mlir::ModuleOp"> {
  let summary = "A model at the ports the design gives it at one value";
  let description = [{
    FoldScout's check of a count whose models have ports that follow it
    (ValidateSizes.cpp). Model `model`, whose ports are the largest value's
    (foldsim-generalize-sizes, a value's constants bound), is brought to the
    ports of the model of the same name in `with`, the design's at that
    value. Without `outputs`: each input becomes the other's of the same name
    (or as `ports` names it), of the same type or of fewer bits and read with
    zeros above; two may become one. With `outputs`: the model is narrowed
    (as foldsim-narrow-widths) and each output of more bits than the other's
    must be bounded by them in every cycle, from the state the simulator
    starts in and its inputs' bits above the design's zero; it is then cut to
    them, and refused by name where the bound is not found. So an input's
    zeros are what its producer's outputs were shown to be. An output in
    `left` goes to an instance that the count leaves out at this value (the
    other model has no such port, and nothing reads it there): dropped, not
    compared. The netlists are
    dropped: the result is for foldsim-same-model.
  }];
  let options = [
    Option<"modelName", "model", "std::string", "", "The model">,
    Option<"with", "with", "std::string", "", "The file with the other">,
    ListOption<"ports", "ports", "std::string",
               "Ports with another name in the other model, as "
               "<port>=<its name there>">,
    Option<"outputs", "outputs", "bool", "false",
           "The outputs (after the inputs and the canonicalizer)">,
    ListOption<"left", "left", "std::string",
               "Outputs to instances that a count leaves out at this value: "
               "no ports of the other model, and dropped; and inputs that "
               "the other model does not have (generalize-sizes' `absent`): "
               "dropped where nothing reads them, refused where something "
               "does">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect", "circt::comb::CombDialect", "circt::seq::SeqDialect",
    "circt::sv::SVDialect"
  ];
}

def CollapsePipelines : Pass<"foldsim-collapse-pipelines", "::mlir::ModuleOp"> {
  let summary = "Take the latency out of each model's fixed-latency pipelines";
  let description = [{
    FoldScout's check of a latency parameter. In each model (a module with
    registers that is not a netlist), every register bit of a fixed-latency
    pipeline (`foldsim-find-pipelines`) is replaced by its next value: a
    pipeline of L layers becomes the function of its inputs it computes. A
    pipeline is feed forward and written on one enable, so two models that
    differ only in a pipeline's layers, and in where its logic sits among
    them, become the same module once canonicalized (after
    `hw-aggregate-to-comb` and `hw-convert-bitcasts`): one is then the other
    with stages of delay alone added. A gated pipeline is collapsed but for
    its last layer, which stays a register written on its enable and gate,
    where the gate is an element of a reset shift chain; one whose gate is
    not, and one with black boxes, are left as they are. Every reset shift
    chain (a valid bit and the tags beside it, `runtime-chains`) then becomes
    its elements that are read, from the farthest from its end on, the first
    taking the chain's input: two models whose chains differ only in depth,
    read as far from their ends, collapse to the same module.

    Writes to `report` (or prints) a line per pipeline: `<model> <k> <layers>
    <stored|kept> <collapsed|gated|left-gated|boxes>`; for each gated one
    collapsed, `gate <model> <k> <c>` (chain group c is its valid chain); and
    a line per chain, in the order of the static fold's analysis: `chain
    <model> <i> <c> <depth> <farthest element read from its end, or -> <the
    register of its last element>`. Not a step of building a simulator: the
    result has no latency.
  }];
  let options = [
    Option<"report", "report", "std::string", "",
           "A file to write the pipelines to">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect",
    "circt::comb::CombDialect",
    "circt::seq::SeqDialect"
  ];
}

def CanonicalOrder : Pass<"foldsim-canonical-order", "::mlir::ModuleOp"> {
  let summary = "Order each model's ops as a walk from its outputs finds them";
  let description = [{
    FoldScout's check of a latency parameter, after
    `foldsim-collapse-pipelines` and the canonicalizer: the ops of each
    module that is not a netlist in the order a depth-first walk from its
    outputs (in their order, each op's operands in theirs, an op once, after
    its operands) finds them, then from its ops of no result (a memory's
    writes) in the body's order, then from what the walks do not reach, in
    the body's order. Two modules that are the same graph then print the same,
    whatever order their ops were in; the text describes the graph, so two
    that print the same are the same.
  }];
}

def FindPipelines : Pass<"foldsim-find-pipelines", "::mlir::ModuleOp"> {
  let summary = "Report the fixed-latency pipelines of each model";
  let description = [{
    Finds, in each model of `models` (all modules with registers if none),
    the pipelines `foldsim-fame5` with `fold-pipelines` simulates without
    threading their state: registers, and black boxes with a pipeline
    contract, whose outputs depend only on their inputs of a fixed number of
    enabled cycles before (see `Pipelines.h`). For each, prints its layers,
    the bits of each, of its inputs and of a stored result, the threaded
    state it replaces and the estimated cost of both ways for the model's
    thread count. Leaves the design as it is.
  }];
  let options = [
    ListOption<"models", "models", "std::string",
               "The models, as <module>=<threads>">,
    Option<"stagingRegisters", "staging-registers", "unsigned", "3",
           "Registers per bit of threaded state besides its memory (3 with "
           "registered state and two state stages)">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect",
    "circt::comb::CombDialect",
    "circt::seq::SeqDialect"
  ];
}

def LowerWideNegation : Pass<"foldsim-lower-wide-negation",
                             "::circt::hw::HWModuleOp"> {
  let summary = "Wide negations as logarithmic prefix logic";
  let description = [{
    Rewrites a negation `comb.sub 0, x` of at least `min-width` bits as
    `x ^ (P << 1)`, P the inclusive prefix OR of x's bits in log2(width)
    stages of `p | (p << d)` (bit i of -x is x[i] XOR the OR of the bits
    below it). A synthesis tool lays the subtraction on a carry chain, one
    carry block per 8 bits on an FPGA, so the depth of `x & -x`, the lowest
    set bit of a priority select, grows with the number of inputs; the
    prefix grows with their log. Exact: the value is the same for every x.
    For the few wide one-hot selects of a design: narrower negations (the
    datapath's) stay on the carry chain, which is as fast up to a few blocks.
  }];
  let options = [
    Option<"minWidth", "min-width", "unsigned", "65",
           "Negations of at least this many bits are rewritten">,
  ];
  let dependentDialects = ["circt::comb::CombDialect", "circt::hw::HWDialect"];
}

def IndexClassInputs : Pass<"foldsim-index-class-inputs", "::mlir::ModuleOp"> {
  let summary = "A model's array input read only at indices: an index output and an element input per read";
  let description = [{
    For each model that the netlist `module` instantiates (and nothing else
    does), at least `min-instances` times: an input of type
    `!hw.array<N x iW>` (N a power of two, at least `min-elements`) whose
    every use is a read -- `hw.array_get` of the input, or of constant,
    in-range `hw.array_slice`s of it, at an index the model computes, of a
    power-of-two array -- and that has fewer reads than elements, and (with
    `inputs-only`) that every instance drives with wiring of the netlist's
    inputs and constants (else: and of the outputs of at most
    `max-producers` instances -- default 1: a folded simulator reads a
    multi-instance producer's elements from a link of every producer
    instance, uncompacted, which costs more than the read registers it
    saves; measured at 32 SMs, l2fs: +343k link memory bits for -4k FF). Each read becomes an output `<input>_index<r>`
    (the element's index in the whole array: the slices' low indices plus
    the get's) and an input `<input>_at<r>` (the element), which every
    instance's netlist drives with `hw.array_get` of the array it passed at
    that index output; the array input is erased. Exact: the model and the
    netlist compute the same values on every cycle (an index of a
    power-of-two array is always in range). The netlist then has a
    combinational path out of the instance and back in, through no logic of
    the model's (the element feeds nothing the index reads).

    For a folded simulator (`foldsim-fold-static`): a crossbar's port
    arbiters each read every bank's data (a class input of N elements per
    instance, held for every instance) but use one element per read; with
    this rewrite the simulator reads that element, at the index the class's
    evaluation computes, in the same host cycle -- one read per index, the
    banks' storage independent of the readers.
  }];
  let options = [
    Option<"module", "module", "std::string", "\"\"",
           "The netlist (the module that instantiates the models)">,
    Option<"minElements", "min-elements", "unsigned", "4",
           "Arrays of at least this many elements">,
    Option<"minInstances", "min-instances", "unsigned", "1",
           "Models of at least this many instances">,
    Option<"inputsOnly", "inputs-only", "bool", "true",
           "Only arrays driven by the netlist's inputs and constants">,
    Option<"maxProducers", "max-producers", "unsigned", "1",
           "With inputs-only=false: arrays of the outputs of at most this many "
           "instances (in each instance's array)">,
    Option<"verbose", "verbose", "bool", "false",
           "Print each input rewritten">,
  ];
  let dependentDialects = ["circt::comb::CombDialect", "circt::hw::HWDialect"];
}

def NarrowShiftAmounts : Pass<"foldsim-narrow-shift-amounts",
                              "::circt::hw::HWModuleOp"> {
  let summary = "Shift amounts narrowed to log2 of the width";
  let description = [{
    Rewrites a shift (`comb.shl`, `comb.shru`, `comb.shrs`) of at least
    `min-width` bits whose amount is not a constant (nor already a zero
    extension of its low ceil(log2 width) bits) as `hi != 0 ? fill : x op
    zext(lo)`, lo the amount's low ceil(log2 width) bits, hi the rest, fill
    zeros (the sign for `shrs`). Exact. The out-of-range test is an OR of
    the high bits (a w-bit `a >= w` compare lowers as a chain, ~w/8 levels),
    and a split evaluation that carries the amount across passes (state in
    RAM, PP captures) carries ceil(log2 width) + 1 bits, not w.
  }];
  let options = [
    Option<"minWidth", "min-width", "unsigned", "17",
           "Shifts of at least this many bits are rewritten">,
  ];
  let dependentDialects = ["circt::comb::CombDialect", "circt::hw::HWDialect"];
}

def CompressAddTrees : Pass<"foldsim-compress-add-trees",
                            "::circt::hw::HWModuleOp"> {
  let summary = "Wide sums of many addends as compressor trees";
  let description = [{
    Gathers a tree of additions into the addends it sums: an addition's
    operand that is another addition of the same width, used there alone, or
    the zero extension of a narrower addition that cannot wrap (the largest
    values its operands' known bits allow fit in its width), used there
    alone. A sum of at least `min-operands` addends is rebuilt as a
    compressor tree of full and half adders (circt::datapath::CompressorTree,
    Dadda's reduction, as `convert-datapath-to-comb` lowers
    `datapath.compress`) reducing the addends' bits to two rows, then one
    addition of the two. A population count over many inputs written as a
    tree of two-input additions (a pairwise adder tree) is the case that
    matters: a synthesis tool lays each addition on a carry chain, so its
    depth grows with a carry chain per level of the tree; the compressor's
    depth grows with log1.5 of the addends, in logic that packs into LUTs.
    Exact: two's-complement sums modulo the width, every addend kept. The
    other additions of the design (fewer addends) are left as they are.
  }];
  let options = [
    Option<"minOperands", "min-operands", "unsigned", "64",
           "Sums of at least this many addends are rewritten">,
  ];
  let dependentDialects = ["circt::comb::CombDialect", "circt::hw::HWDialect"];
}

def LocalizeReadAddresses : Pass<"foldsim-localize-read-addresses", "::mlir::ModuleOp"> {
  let summary = "Copy a memory read's address registers across kept class boundaries";
  let description = [{
    For each asynchronous-read memory that seq-retime-firmem-reads would make
    synchronous (it asks for block RAM, or `mode=auto` and at least
    `min-bits` bits): where its read address is computed from registers,
    from outputs of kept instances (class modules, not inlined) and from the
    memory module's own inputs, and the next value of each such boundary
    signal can be computed (its cone, followed down through nested kept
    instances and up through module inputs to every instance's parent, ends
    at constants and synchronous registers clocked by the memory's write
    clock): a module whose output is crossed gets an output
    `<output>_foldsim_next` with that output's next value (its registers'
    next values, synchronous resets applied), a module whose input is crossed
    an input `<input>_foldsim_next` that every instance feeds with the next
    value of its operand, and the memory's module a register of each next
    value at its boundary; the address is computed from those registers,
    equal to the boundary signals on every cycle after the first edge. The
    read can then be retimed with every module boundary kept.
  }];
  let options = [
    Option<"mode", "mode", "std::string", "\"off\"",
           "Memories without a hint: off (leave alone) or auto">,
    Option<"minBits", "min-bits", "uint64_t", "0",
           "In auto mode, leave unhinted memories of fewer bits alone">,
    Option<"verbose", "verbose", "bool", "false",
           "Print how many reads were localized">,
  ];
  let dependentDialects = ["circt::comb::CombDialect", "circt::seq::SeqDialect"];
}

def SyncAsyncResets : Pass<"foldsim-sync-async-resets", "::circt::hw::HWModuleOp"> {
  let summary = "Simulate registers with an asynchronous reset cycle by cycle";
  let description = [{
    A simulator steps the target a cycle at a time, with the reset one of the
    cycle's inputs. A register reset asynchronously then holds its reset value
    in every cycle the reset is asserted, from that cycle's start, and its
    value otherwise. It becomes a register reset synchronously, which holds
    the reset value from the cycle after, read through a select on the reset:
    the same value in every cycle. Its next value, which a reset overrides,
    is unchanged.
  }];
  let dependentDialects = ["circt::comb::CombDialect", "circt::seq::SeqDialect"];
}

def SplitMaskedMemories
    : Pass<"foldsim-split-masked-memories", "::circt::hw::HWModuleOp"> {
  let summary = "Split byte-masked memories into 64-bit columns";
  let description = [{
    A block RAM's byte lanes are 9 bits wide, so a memory masked in 8-bit
    bytes and wider than 64 bits packs 9 of its bytes in each 72-bit RAM
    column, the ninth in the parity bits under a write enable of its own,
    and merges the other bytes back on a write through logic around the RAM.
    On the V80, such columns lost the bits of one RAM half on byte-masked
    writes, which no simulation of the netlist shows. Split into memories of
    64 bits and 8 mask bits, each byte is one RAM byte lane and the parity
    bits stay unused: a few more RAMs and no merge logic.
  }];
  let dependentDialects = ["circt::comb::CombDialect", "circt::seq::SeqDialect"];
}

def MergeMemories
    : Pass<"foldsim-merge-memories", "::circt::hw::HWModuleOp"> {
  let summary = "Merge memories of equal ports side by side";
  let description = [{
    Memories with one unmasked write port and one read port whose addresses,
    enables and clocks are the same values up to copies (registers and logic
    of one kind and attributes, names aside, over the same operands) take the
    same entries at the same host cycles: laid side by side in one memory of
    at most `max-bits` bits, they read and write as before, in fewer and
    fuller RAM columns. The constant-shell fold's link mailboxes.
  }];
  let options = [
    Option<"maxBits", "max-bits", "unsigned", "512",
           "The widest merged memory, in bits">,
  ];
  let dependentDialects = ["circt::comb::CombDialect", "circt::seq::SeqDialect"];
}

def MemoriesToRegisters
    : Pass<"foldsim-memories-to-registers", "::mlir::ModuleOp"> {
  let summary = "Keep the named memories as registers, a register an entry";
  let description = [{
    `circt-verilog --detect-memories` makes a memory of every register array
    it can, also of an associative table such as a cache's MSHR address
    table, whose every entry is read every cycle for a match: a memory with
    as many read ports as entries, each at a constant address. Folded, such
    a memory is a store of its depth times the instances, copied once per
    read port (distributed RAM has one read port a copy), where its entries
    kept as registers are a row of the copy's state per instance, read
    whole, and a read at a constant address is a wire.

    Each memory of `memories` (`<module>:<name>`, the memory's `name`)
    becomes a register per entry, `<name>_<entry>`, of the memory's width:
    a read at a constant address is that register (zero past the depth), a
    read at another address a select among them (zero past the depth); each
    write port, in the order of the module, loads the entry it addresses
    when enabled, a mask lane at a time, a later port's write over an
    earlier one's. Only memories read combinationally and written a cycle
    later (read latency 0, write latency 1), without read-write ports or an
    initial content, whose write ports share one clock, can be registers;
    another named is left a memory, with a warning. `foldsim --memory-
    registers` chooses the memories (foldsim_storage.py prices both forms).
  }];
  let options = [
    ListOption<"memories", "memories", "std::string",
               "The memories to keep as registers, as <module>:<name>">,
  ];
  let dependentDialects = [
    "circt::hw::HWDialect",
    "circt::comb::CombDialect",
    "circt::seq::SeqDialect"
  ];
}

def TableRoms : Pass<"foldsim-table-roms", "::circt::hw::HWModuleOp"> {
  let summary = "A register index's constant tables as one registered block ROM";
  let description = [{
    The constant tables (hw.aggregate_constant) of one depth that a module
    reads at one register index -- or at any of its replicas (the same next
    value, reset, reset value and clock) -- become one table of their rows
    side by side, read at the index's next value (its reset applied) and
    registered: the register holds, in every host cycle, what each old read
    gave, and each old read becomes a slice of it. The table is a wire with
    rom_style "block": a block RAM ROM with its output register instead of a
    LUT select per table and replica. Exact by construction. Applies to
    modules whose name starts with `prefix` (the simulator level and its SLR
    group modules), tables of at least `min-depth` entries, ROMs of at least
    `min-bits` bits; a merge past `max-bits` (Vivado's 1,000,000-bit
    variable limit) is several ROMs of whole tables, each at most that size.
  }];
  let options = [
    Option<"prefix", "prefix", "std::string", "\"foldsim_sim\"",
           "Only modules whose name starts with this">,
    Option<"minDepth", "min-depth", "uint64_t", "512",
           "The fewest entries a table merged into a ROM has">,
    Option<"minBits", "min-bits", "uint64_t", "18432",
           "The fewest bits a ROM holds (a RAMB18)">,
    Option<"maxBits", "max-bits", "uint64_t", "1000000",
           "The most bits one ROM declaration holds (Vivado's variable limit, "
           "Synth 8-4556): a larger merge is cut into ROMs of whole tables, each "
           "read at the same index and registered">,
    Option<"selects", "selects", "bool", "true",
           "Also reads at a select of the index register and a constant "
           "index (a position held at its idle value in a bubble): the ROM "
           "read at the register's next value, the constant's entry selected "
           "after it">,
    Option<"verbose", "verbose", "bool", "true",
           "Report each module's ROMs on stderr">,
  ];
  let dependentDialects = ["circt::comb::CombDialect", "circt::hw::HWDialect",
                           "circt::seq::SeqDialect", "circt::sv::SVDialect"];
}

def ReplicateControls
    : Pass<"foldsim-replicate-controls", "::circt::hw::HWModuleOp"> {
  let summary = "Bound the loads of the static fold's slot controls by replicas";
  let description = [{
    `foldsim-fold-static` marks each register it makes as a copy of a slot's
    controls (`foldsim.control`): a region's instance index, staged index and
    state pass, a link group's state pass, instance and bank. Such a register
    drives the address or write enable of every store its region or group
    holds, a few hundred to thousands of LUT pins on one net with no logic
    between: on the V80 the route alone takes most of a 4 ns period.

    Each marked register whose loads exceed `loads` becomes several: replicas
    with the same next value, clock, reset and preset, so they all hold the
    register's value on every host cycle, each driving a group of at most
    `loads` loads, the loads in module order so that a group is a submodule's
    stores. A load is a pin per bit of the register: a LUT memory's address,
    enable or mask is its width times its depth in 32-entry LUTs, a block
    RAM's a pin per 36 bits and 1024 entries; a select's condition is its
    width, anything else one. A LUT memory is one of at most 64 entries, one
    read asynchronously (read latency 0, which no block RAM has: synthesis
    builds it of LUTs however deep), or one whose `ram_style` says
    distributed or registers; `ram_style` block or ultra makes any memory a
    block RAM. Concatenations, extractions, bit casts, replications and
    inversions of the register are wiring, copied with it. A LUT memory or a
    select whose one port is over `loads` is first split by bits into parts of
    at most `loads` (a memory in whole mask bits). The replicas and the register get
    `DONT_TOUCH`. The simulator's behavior is the same on every host cycle.

    The marks are removed in any case; `loads` 0 replicates nothing.

    With `fanout` N, any other register of more than N loads is replicated
    the same way (groups of at most N), muxes and LUT memories it drives over
    N split first; with `fanout-logic` the loads are counted, and the logic
    copied, through one-LUT logic (`isLutLogic`) as well. Replicas hold the
    register's value on every host cycle and copied logic computes the same
    function of them: cycle for cycle the same simulator.
  }];
  let options = [
    Option<"loads", "loads", "unsigned", "96",
           "The most loads a marked register or a replica drives; 0: none "
           "replicated">,
    Option<"fanout", "fanout", "unsigned", "0",
           "Also every other register (the copies' own state and the "
           "simulator's read selects) of more loads than this: replicated "
           "the same way, each replica at most this many; 0: none">,
    Option<"fanoutLogic", "fanout-logic", "bool", "false",
           "With fanout: the one-LUT logic between such a register and its "
           "loads (a one-bit result of at most six input bits: a reset or "
           "enable decoded from a few flops) is copied with each replica, so "
           "the net past it is bounded too">,
  ];
  let dependentDialects = ["circt::comb::CombDialect", "circt::seq::SeqDialect",
                           "circt::sv::SVDialect"];
}

def SlrSplit : Pass<"foldsim-slr-split", "::mlir::ModuleOp"> {
  let summary = "Split a module into parts, one per SLR, cut at registers";
  let description = [{
    The module `module` (a class copy of a folded simulator, too large for
    one SLR) becomes `parts` modules `<module>_p<k>`, each instantiated in
    its place as `<prefix><module>_p<k>`, so that a floorplan can hold each
    part in an SLR of its own. The map (`map`, a file: one integer per op of
    the module's body in order, its part, or -1 for an op copied into every
    part that reads it; foldsim_slr_split.py --apply-map writes it from a
    min-cut of the netlist) gives the parts. Constants are copied into every
    part. A memory's ports must be in its part.

    Every value that crosses from one part to another leaves its part from
    a register: a flop, a memory's registered read, or an instance's output.
    The split changes no cycle and no schedule: no register is added, and
    the crossing is a flop's output driving a super long line (the folded
    pipeline's registers, its read registers and stage registers, are the
    cut). Logic of another part that a part reads (`copy-logic`, default) is
    copied into it, up to registers; a combinational memory read across
    parts is an error (its memory would have to move), as is any
    combinational crossing without `copy-logic`. A register or memory the
    map replicates (-1) is copied whole, with its logic, into every part
    that reads it: the fold's counters and their decodes, which each part
    then keeps in lockstep from the same inputs.
  }];
  let options = [
    Option<"moduleName", "module", "std::string", "\"\"",
           "The module to split">,
    Option<"mapPath", "map", "std::string", "\"\"",
           "The map: one part (or -1) per op of the module's body, in order">,
    Option<"parts", "parts", "unsigned", "2", "The parts">,
    Option<"prefix", "prefix", "std::string", "\"fs_split_\"",
           "The parts' instance names' prefix (the floorplan finds them)">,
    Option<"copyLogic", "copy-logic", "bool", "true",
           "Copy another part's logic a part reads into it (else an error)">,
    Option<"crossing", "crossing", "std::string", "\"source\"",
           "source: a crossing leaves its part from a register, no register "
           "added; txrx: every crossing a send and a receive register "
           "(USER_SLL_REG, DONT_TOUCH), the module retimed around them (each "
           "op a lag, a memory's writes up to `slack` later than its reads, "
           "the outputs `latency` late: the class's split-latency)">,
    Option<"latency", "latency", "unsigned", "2",
           "crossing=txrx: the host cycles the outputs come late (the fold's "
           "split-latency for the class)">,
    Option<"lagsPath", "lags", "std::string", "\"\"",
           "crossing=txrx: each output as late as its own value (no padding to "
           "`latency`), its lag written here as `<class> <output> <n>` lines: "
           "the fold's split-latency-file for the class">,
    Option<"alignStyle", "align-style", "std::string", "\"register\"",
           "crossing=txrx: the alignment chains (two stages or more) as "
           "flops (register: srl_style=register, the default; flops are the "
           "plentiful resource where LUTs bind), shift-register LUTs (srl: "
           "srl_style=srl), or Vivado's choice (auto: no attribute)">,
    Option<"slack", "slack", "unsigned", "8",
           "crossing=txrx: host cycles a memory's writes may land later than "
           "its reads are taken (under the class's state gap)">,
  ];
  let statistics = [
    Statistic<"numCutValues", "cut-values", "Values crossing between parts">,
    Statistic<"numCutBits", "cut-bits", "Bits crossing between parts">,
    Statistic<"numCopiedLogic", "copied-logic", "Logic ops copied into a reading part">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect",
                           "circt::sv::SVDialect"];
}

def OutlineScopes : Pass<"foldsim-outline-scopes", "::mlir::ModuleOp"> {
  let summary = "Outline the iterations of a generate loop of a flat module";
  let description = [{
    A generate loop (`for (genvar i ...) begin : g_in`) of a module leaves,
    once the module is flat, registers named `g_in_<i>.<...>` and no module
    of its own. For each `MODULE:PREFIX=NAME` of `scopes`, the registers of
    MODULE named PREFIX<i>.<...> are grouped by i; each group, with the
    logic whose users are all in it (back from the registers' next and reset
    values), becomes an instance `PREFIX<i>.NAME` of one generated module NAME,
    when the iterations are the same logic: an op whose attributes differ
    between iterations (an extract of each iteration's own bit) stays in the
    parent, its result an input; constants that differ are inputs. The same
    ops on the same values. Prints `outline-scopes: cell NAME (...)`; the
    module can then be folded as a class (a loop's iterations its
    instances).
  }];
  let options = [
    ListOption<"scopes", "scopes", "std::string",
               "MODULE:PREFIX=NAME: the generate loop of MODULE whose "
               "registers are named PREFIX<i>. and the module to make of it">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect"];
}

def SplitArrayRegisters : Pass<"foldsim-split-array-registers", "::circt::hw::HWModuleOp"> {
  let summary = "A register per element of an array register read only by constant index";
  let description = [{
    A register of array type (no symbol, no preset) whose every reader is a
    `hw.array_get` at a constant index becomes a register per element, each
    taking that element of the next value and of the reset value; nested
    arrays split level by level. The same bits in every cycle. An RTL array
    written in one process (`s_hit[o][i] <= ...` over loops) is then
    per-element state: logic that reads one element alone, with its register,
    can move into a model (foldsim-extract-models absorb-exclusive with
    absorb-registers), e.g. a switch's per-output snapshot into the class of
    that output's arbiter.
  }];
  let options = [
    Option<"maxElements", "max-elements", "unsigned", "0",
           "Split arrays of at most this many elements (0: any)">,
    ListOption<"modules", "modules", "std::string",
               "Only in these modules (all if empty)">,
  ];
  let statistics = [
    Statistic<"numSplit", "split", "Array registers split">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect"];
}

def RemoveDeadState : Pass<"foldsim-remove-dead-state", "::circt::hw::HWModuleOp"> {
  let summary = "Remove registers and memories that no output observes";
  let description = [{
    A register, memory or combinational value is live when it reaches an
    output of the module, an instance's input or an op with side effects,
    through any number of registers and memories (a memory is live when one
    of its read ports is; its writes then are). Everything else is removed:
    it can change no output in any cycle. Canonicalization already removes
    an unused value, but not state in a cycle of its own, such as a counter
    whose only reader is its own increment: an unconnected performance
    counter (`VX_stream_xbar`'s collision count, quadratic in its inputs)
    keeps its whole cone. Registers and memories with a symbol stay.
  }];
  let options = [
    Option<"keepObservers", "keep-observers", "bool", "false",
           "FOLDSIM_PROFILE: observers (foldsim/Observers.h: registers and "
           "wires named foldsim_obs_<kind>__<label>) and what they read stay: "
           "they are read out of band">,
  ];
  let statistics = [
    Statistic<"numRemoved", "removed", "Ops removed">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect"];
}

def Observers : Pass<"foldsim-observers", "::mlir::ModuleOp"> {
  let summary = "Check each module's observers and give it its target cycle";
  let description = [{
    FOLDSIM_PROFILE. An observer (foldsim/Observers.h: a register or wire
    named `foldsim_obs_<kind>__<label>`) is state and logic beside the target
    that the target must not read: a counter of an event, a monitor. For each
    module with observers the pass checks that nothing but observers, and
    logic only they read, depends on one (a register, a memory's port, an
    instance or an output that does is refused by name: with that, the module
    without its observers computes the same outputs in every cycle), that
    their names are unique and that they are on one clock without a reset;
    and adds the module's target-cycle counter (`foldsim_obs_tick__t`,
    `tick-bits` bits, an accumulator of one), by which `foldsim-fold-static`
    samples every instance at the same target cycle.
  }];
  let options = [
    Option<"tickBits", "tick-bits", "unsigned", "16",
           "The bits of a module's target-cycle counter: a sample is at most "
           "2^tick-bits target cycles after the one before">,
  ];
  let statistics = [
    Statistic<"numModules", "modules", "Modules with observers">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect",
                           "circt::comb::CombDialect"];
}

def LiftCounters : Pass<"foldsim-lift-counters", "::mlir::ModuleOp"> {
  let summary = "Make the design's own counters observers, read out of band";
  let description = [{
    FOLDSIM_PROFILE. A counter is found by structure: a register whose next
    value, through the selections of its reset, clear and enable, is itself
    plus or minus something. A dead one (no output of its module depends on
    it; `foldsim-remove-dead-state` would delete it) becomes an observer of
    kind `cnt` (foldsim/Observers.h), the dead registers its cone reads its
    `aux` state, its reset a selection in its next value. With `watch`, a
    live one whose value the target only selects (into a register, a
    memory's write data, an output; never an operand of arithmetic, a
    comparison, a selector or an address) keeps its place in the target and
    is named `foldsim_obs_reg__<label>`: `foldsim-fold-static profile` samples
    it with the observers, at no state of its own. With `cut`, such a
    counter's readout is cut instead (the target reads zero where it read the
    counter) and the counter, dead now, is lifted as a dead one: it leaves
    the links. Refused by name when a count (of any counter) depends on a
    readout, or when the counter's cone holds a memory.

    `split` (the user's list, `MODULE.REG[:instead]`): each named counter
    whose increment sums events of several child instances gets a counter
    per child as well (or, `:instead`, in place of its own lifting): an
    observer of kind `cnt` in the same module, labelled `<reg>_<child>`,
    whose next value is the counter's with the register replaced by the
    child's counter and each sum restricted to that child's terms (its
    reset, clear and enable shared), so it counts exactly the child's share.
    A term (after taking sums, low bits and zero extensions apart) is a
    child's when its logic in the module, through registers, reads the
    ports of one instance alone. Refused by name: a register that is no
    counter of that shape (a reset, clear or load to a value other than
    zero; a value written into it, by software or from other state; its own
    value selecting its next, as a saturating counter or one that wraps at
    a bound of its own; a count down; other arithmetic on its own value), a
    term of no child (the module's own event, or a child flattened into it),
    a term two children share, a term through a memory. Wrapping at its
    width is kept: a child's counter has the counter's width. Report records
    `source: split`, `split_of` (the counter's RTL name), `child`. With
    `split-only`, nothing else is lifted. Runs before
    `foldsim-remove-dead-state{keep-observers}`. `report` is the events list
    the renamed are appended to, each with the name it had (`rtl`).
  }];
  let options = [
    Option<"watch", "watch", "bool", "false",
           "Also sample the live counters the target only reads out">,
    Option<"cut", "cut", "bool", "false",
           "Cut the target's readout of the read-out counters (it reads zero) and lift them "
           "as dead ones; refused by name where a count depends on a readout">,
    Option<"values", "values", "std::string", "\"\"",
           "foldsim-observer-values' report: a register of only some values of "
           "a run-time enable, lifted dead (cnt), is held at zero at the others">,
    Option<"cutOnly", "cut-only", "bool", "false",
           "Only cut the readouts as `cut` does (no observer, no report): the target of a "
           "`cut` build without its observers">,
    Option<"report", "report", "std::string", "\"\"",
           "The events list (JSON) to append the lifted counters to">,
    ListOption<"split", "split", "std::string",
               "Counters to split into a counter per child instance: MODULE.REG, or "
               "MODULE.REG:instead (the counter itself not lifted); refused by name where "
               "the split is not exact">,
    Option<"splitOnly", "split-only", "bool", "false",
           "Only split the `split` counters (lift no other counter)">,
  ];
  let statistics = [
    Statistic<"numLifted", "lifted", "Dead counters made observers">,
    Statistic<"numSplit", "split", "Per-child counters made of split counters">,
    Statistic<"numWatched", "watched", "Read-out counters sampled in place">,
    Statistic<"numLeft", "left", "Dead counters left dead (their cone holds a memory)">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect",
                           "circt::comb::CombDialect"];
}

def StripObservers : Pass<"foldsim-strip-observers", "::mlir::ModuleOp"> {
  let summary = "Remove every observer and the logic only observers read";
  let description = [{
    FOLDSIM_PROFILE. The design without its observers
    (`foldsim-observers`): each observer, the logic between observers, and
    the logic that then feeds nothing, and a run-time input
    (`foldsim.runtime_inputs`) that only observers read (a size's bit that
    holds an observer some values lack at zero: foldsim-generalize-sizes),
    from the module and its instances. What is left is the target, to
    compare with the design before any observer was added. `names`: a
    foldsim-lift-counters report (JSON); each watched register (kind `reg`,
    the target's own) is given its RTL name (`rtl`) back.
  }];
  let options = [
    Option<"names", "names", "std::string", "",
           "foldsim-lift-counters' report: the watched registers' RTL names">,
  ];
  let statistics = [
    Statistic<"numRemoved", "removed", "Ops removed">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect"];
}

def ProfileStructural : Pass<"foldsim-profile-structural", "::mlir::ModuleOp"> {
  let summary = "Events every model has, found by structure (FOLDSIM_PROFILE, C4)";
  let description = [{
    FOLDSIM_PROFILE, on models.mlir (after the models are extracted and
    optimised, before foldsim-observers). For each model (each `modules`, or
    every one but the netlist), the observers (foldsim/Observers.h) of the
    `events` asked for: `active` (target cycles in which the instance's state
    changes: a register's next value differs, or a memory write port is
    enabled), `toggles` (the register bits that change, summed: a switching
    proxy of the state), `memports` (per memory, its read ports and its write
    ports enabled in a cycle) and `links` (per output port, cycles in which
    it differs from the cycle before; an `aux` register keeps the value
    before). Observers are left out of every event. A model with no clock
    or several is skipped (refused by name when named in `modules`). The
    observers' metadata is appended to `report` (profile_events.json).
  }];
  let options = [
    Option<"events", "events", "std::string", "\"active\"",
           "Comma-separated: active, toggles, memports, links">,
    Option<"modules", "modules", "std::string", "\"\"",
           "Comma-separated models (empty: every model but the netlist)">,
    Option<"width", "width", "unsigned", "16", "The accumulators' bits">,
    Option<"togglesChunk", "toggles-chunk", "unsigned", "0",
           "toggles: one counter a chunk of this many state bits (their sum is "
           "the count; a shallower popcount each), 0: one counter">,
    Option<"report", "report", "std::string", "",
           "profile_events.json: the list the observers are appended to">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect",
                           "circt::comb::CombDialect"];
}

def SnapshotPort : Pass<"foldsim-snapshot-port", "::mlir::ModuleOp"> {
  let summary = "A sweep engine that reads a held simulator's state out";
  let description = [{
    State snapshot (C10). In the static fold's simulator `sim`, every store of
    target state that the fold's snapshot map (`foldsim-fold-static
    snapshot-map`) names is read out as 64-bit words in a fixed order, on
    `snap_valid` / `snap_ready` / `snap_bits`, from a pulse on `snap_start`
    to `snap_done`. The simulator must be held between frames while the sweep
    runs (no input token offered, or `advance` low): the engine takes the
    stores' read addresses. Each word is held `hold` host cycles before it is
    offered. The order goes to `layout` (JSON) for the host.
  }];
  let options = [
    Option<"sim", "sim", "std::string", "\"foldsim_sim\"",
           "The simulator's top module">,
    Option<"map", "map", "std::string", "\"\"",
           "The fold's snapshot map (snapshot-map)">,
    Option<"layoutFile", "layout", "std::string", "\"\"",
           "Where the order of the words is written (JSON)">,
    Option<"hold", "hold", "unsigned", "4",
           "Host cycles a word's address is held before the word is offered">,
    Option<"ownPorts", "own-ports", "bool", "false",
           "Each memory is read through a read port of its own at the "
           "engine's address (no select on its first read port's address: "
           "the simulator's read paths keep their depth; a second read port "
           "costs area: a LUT RAM is duplicated)">,
    Option<"profile", "profile", "std::string", "\"\"",
           "The fold's profile sources (profile-report): with it, and a "
           "simulator with a profile stream (prof_valid / prof_ready / "
           "prof_bits), the words go on that stream as records of kind 6 "
           "(a source of their own, the next id after the report's), not on "
           "snap_valid / snap_ready / snap_bits">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect",
                           "circt::comb::CombDialect"];
}

def SnapshotRestore : Pass<"foldsim-snapshot-restore", "::mlir::ModuleOp"> {
  let summary = "A write engine that restores a held simulator's state";
  let description = [{
    State restore (C10). In the static fold's simulator `sim`, every store of
    target state the fold's snapshot map names (the readout's stores, in the
    readout's order) is written from 64-bit words the host offers on
    `restore_valid` / `restore_ready` / `restore_bits`, from a pulse on
    `restore_start` to `restore_done`; each store's first write port (or a
    register's next value) behind a select. The simulator must be held while
    the words are taken. The design is built with foldsim-restore-prime: the
    host then runs one target cycle with the hold input at 1 (its outputs
    discarded), which computes what the simulator keeps between frames from
    the restored state. The order goes to `layout` (JSON).
  }];
  let options = [
    Option<"sim", "sim", "std::string", "\"foldsim_sim\"",
           "The simulator's top module">,
    Option<"map", "map", "std::string", "\"\"",
           "The fold's snapshot map (snapshot-map)">,
    Option<"layoutFile", "layout", "std::string", "\"\"",
           "Where the order of the words is written (JSON)">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect",
                           "circt::comb::CombDialect"];
}

def ProfileCovers : Pass<"foldsim-profile-covers", "::mlir::ModuleOp"> {
  let summary = "An immediate cover in a clocked procedure becomes a counter "
                "(FOLDSIM_PROFILE, C1; Moore IR)";
  let description = [{
    FOLDSIM_PROFILE, on circt-verilog --ir-moore's output (the driver then
    lowers it with foldsim-moore-to-hw). Each immediate `cover (c)` in an
    always_ff or always procedure clocked on one posedge becomes
    `foldsim_cov_<label> <= foldsim_cov_<label> + c` at its place, on a new
    variable of `width` bits starting at zero: the lowering makes it a
    register of the procedure (a cover left in the procedure would keep it
    from being lowered at all), which foldsim-profile-events names an `acc`
    observer. The label is read from the source at the cover's location
    (`cover_l<line>` without one). A cover in a procedure with another event
    (an asynchronous reset) or a negedge is refused by name.
  }];
  let options = [
    Option<"width", "width", "unsigned", "16", "The counters' bits">,
    Option<"drop", "drop", "bool", "false",
           "Erase every cover (immediate, deferred, property) instead: a build "
           "without --profile, whose covers have no effect on the target">,
    Option<"prints", "prints", "bool", "false",
           "C9: each $display / $write / $fwrite in a clocked procedure a "
           "print record (a trace record; --profile-prints); else dropped">,
    Option<"printsReport", "prints-report", "std::string", "",
           "profile_prints.json: each print record's message for the host">,
  ];
  // (The Moore dialect: declared by the pass itself, built only with
  // FOLDSIM_PROFILE.)
}

def MooreToHW : Pass<"foldsim-moore-to-hw", "::mlir::ModuleOp"> {
  let summary = "circt-verilog's lowering from --ir-moore to --ir-hw "
                "(FOLDSIM_PROFILE)";
  let description = [{
    The pipelines circt-verilog runs after --ir-moore
    (populateMooreToCorePipeline, populateLlhdToCorePipeline) with the
    options the driver gives circt-verilog, so that an import in two steps
    with a Moore pass between is the import in one with that pass.
  }];
  let options = [
    Option<"detectMemories", "detect-memories", "bool", "true",
           "circt-verilog --detect-memories">,
    Option<"preserveUnpackedPorts", "preserve-unpacked-ports", "bool", "false",
           "circt-verilog --preserve-unpacked-ports">,
    Option<"maxUnrollTripCount", "max-unroll-trip-count", "unsigned", "1024",
           "circt-verilog --max-unroll-trip-count">,
    Option<"partsReport", "parts-report", "std::string", "\"\"",
           "State snapshot (C10): a register the import makes of a part of a "
           "signal (an `always` block per bit or element of a vector) is "
           "named `<signal>__part<lsb>`, not `<signal>` which its other parts "
           "share, and where it is in the signal is written here (JSON: per "
           "module, per register: signal, lsb, bits, signal_bits)">,
  ];
}

def ProfileEventsImport
    : Pass<"foldsim-profile-events-import", "::mlir::ModuleOp"> {
  let summary = "The events of the RTL become named taps (FOLDSIM_PROFILE, C1)";
  let description = [{
    FOLDSIM_PROFILE, run by the driver right after circt-verilog --ir-hw and
    only with --events / --profile. Each net or register with the SV
    attribute `foldsim_event = "label"` (`foldsim_kind`: accumulate (the
    default), identity, max, min or histogram:B1,B2,...; `foldsim_width`:
    the counter's bits), each `cover property` of one cycle clocked on a
    posedge (`disable iff` leaves its cycles out), and each immediate `cover`
    in a process clocked on one posedge or in always_comb (counted when the
    process reaches it and it holds), becomes a tap: an `hw.wire` with an
    inner symbol and a `foldsim.event` {label, kind, origin, src[, width]},
    which flattening keeps and names by its instance path. A cover's label is
    read from the source at its location (circt-verilog drops it: import with
    --mlir-print-debuginfo); an unlabelled one is `cover_l<line>`. Shapes that
    are not one value a target cycle are refused by name. The covers go, and
    a process left without effect with them.
  }];
  let options = [
    Option<"report", "report", "std::string", "",
           "Write the taps (module, label, kind, width, symbol, source) as "
           "JSON here">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::comb::CombDialect"];
}

def ProfileEvents : Pass<"foldsim-profile-events", "::mlir::ModuleOp"> {
  let summary = "The taps of the flat design become observers (FOLDSIM_PROFILE, C1)";
  let description = [{
    FOLDSIM_PROFILE, on the flat design (each tap of
    `foldsim-profile-events-import` now in a class module or the top): each
    tap becomes the observer of its kind (foldsim/Observers.h: `acc`, `val`,
    `max`, `min`, `hist<k>`) on the module's one clock, named
    `<path>/foldsim_obs_<kind>__<label>` by its instance path and generate
    scopes, and is removed. A module with no clock or several is refused by
    name. The observers' metadata is appended to `report`
    (profile_events.json).
  }];
  let options = [
    Option<"width", "width", "unsigned", "16",
           "The bits of an accumulator whose event names none">,
    Option<"report", "report", "std::string", "",
           "profile_events.json: the list the observers are appended to">,
    Option<"tickBits", "tick-bits", "unsigned", "16",
           "The bits of a target cycle (--profile-tick-bits): a host window's "
           "bounds (C7)">,
    Option<"triggerWindow", "trigger-window", "unsigned", "8",
           "A global trigger's ring of armed bits (--profile-trigger-window; "
           "a power of two, 2 to 64)">,
    Option<"triggerLatency", "trigger-latency", "unsigned", "2",
           "A global trigger's gate in cycle T is the armed value from the "
           "conditions of cycles before T - L + 1 (--profile-trigger-latency)">,
    Option<"assertStop", "assert-stop", "bool", "false",
           "C9: each assert's failure also an `asf` wire, which the fold's "
           "simulator ORs into prof_hold (--profile-assert-stop)">,
  ];
  // (sv: an observer wire's attribute.)
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect",
                           "circt::comb::CombDialect", "circt::sv::SVDialect"];
}

def RestorePrime : Pass<"foldsim-restore-prime", "::mlir::ModuleOp"> {
  let summary = "A target input that holds every register and memory (restore)";
  let description = [{
    State restore (C10). The design's top `top` gains the input `port`, passed
    down to every module that keeps state: while it is 1 every register keeps
    its value (its next value itself, its reset off), no memory is written and
    no registered read takes a new word; while it is 0 the design is the
    design. A simulator whose stores were written with a snapshot
    (foldsim-snapshot-restore) runs one target cycle with it at 1: its own
    logic then computes every value it keeps from frame to frame from the
    restored state (early links, early output tokens), and the next cycle is
    the snapshot's. Refused by name: instances of modules without a body,
    asynchronous resets, read-write memory ports, other forms of state.
  }];
  let options = [
    Option<"top", "top", "std::string", "\"\"", "The design's top module">,
    Option<"port", "port", "std::string", "\"restore_prime\"",
           "The input's name">,
    Option<"report", "report", "std::string", "\"\"",
           "Where each memory's registered reads under the hold are written "
           "(JSON: per module, `reread` -- a register retimed into the "
           "memory, read again at its value -- or `hold`)">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect",
                           "circt::comb::CombDialect"];
}

def SplitRegisterBits : Pass<"foldsim-split-register-bits", "::mlir::ModuleOp"> {
  let summary = "Every register as one register per bit (an analysis)";
  let description = [{
    State snapshot (C10). Each register of more than one bit becomes a
    register per bit named `<name>@<bit>`. Run before the driver's own passes
    on a copy of the design, it tells which bits of a register those passes
    leave (they keep a narrowed register's name, not its bits). Never part of
    a simulator. `report`: every register's bits and reset value (JSON).
  }];
  let options = [
    Option<"report", "report", "std::string", "\"\"",
           "Where the registers' bits and reset values are written (JSON)">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect",
                           "circt::comb::CombDialect"];
}

def TrackRegisterBits : Pass<"foldsim-track-register-bits", "::mlir::ModuleOp"> {
  let summary = "Follow each register's bits through the passes (an analysis)";
  let description = [{
    State snapshot (C10). Put around the driver's own passes in a run of the
    same pipeline on the same design: `step=start` tags each register (in its
    location, which no pass reads and the output does not print); after each
    pass `step=after pass=<its name>` accounts for every register: unchanged,
    narrowed by seq-reg-const-prop (the bits it keeps and its other bits'
    constants, from the value it leaves in the register's place), removed as
    unread (foldsim-remove-dead-state; symbol-dce), cut into a class's model
    (foldsim-extract-models) or a memory's read (seq-retime-firmem-reads);
    anything else makes its bits unknown. `step=reparse`: the design printed
    and read again, as between two tools (the order of a value's uses, which
    some passes follow, is then as the next tool has it).
    `step=canonicalize` runs the canonicalizer as `canonicalize` does, with a
    listener for what a register is replaced with (its constant) or erased
    (unread). `step=end report=<file>`: per register left, the design's bits it
    holds; per register of the design, its removed bits' constants (JSON).
  }];
  let options = [
    Option<"step", "step", "std::string", "\"after\"",
           "start, after, canonicalize, reparse or end">,
    Option<"pass", "pass", "std::string", "\"\"",
           "step=after: the pass just run (its name)">,
    Option<"report", "report", "std::string", "\"\"",
           "step=end: where the report is written (JSON)">,
  ];
  let dependentDialects = ["circt::hw::HWDialect", "circt::seq::SeqDialect",
                           "circt::comb::CombDialect"];
}

#endif // FOLDSIM_PASSES
