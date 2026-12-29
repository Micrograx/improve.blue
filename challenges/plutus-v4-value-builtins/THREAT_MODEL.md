# Threat model

Required before launch; reviewed in the PR that opens the challenge. Answer
every question. "N/A" needs a reason.

What is judged: Haskell. A submission patches `Value.hs` and `Arrays.hs` of
plutus-core. The judge compiles plutus-core and its own harness with them into
one program, and runs that. So there are two things to protect: the answers and
the count, from code that is wrong or dishonest, and the machine and the
repository, from code that is hostile. [SECURITY.md](../../SECURITY.md) has the
trust model that all challenges share.

## How could a wrong answer pass the verifier?

- Finite or reusable inputs, including constant tables: the inputs come from
  `CB_SEED`, which cb draws after the build. Policies, tokens, amounts, operands
  and array contents are all drawn from it, so there is no fixed table of
  answers to learn. Some things are the same on every run: the kinds of
  operation and their number, the sizes of the values, the four grid values
  (8, 32, 128 and 256 policies), and the operations at the limits. A builtin
  that is wrong only on a shape that no run makes would pass. Review reads for
  that: a fast path must be right for every input.
- Caching or precomputation across cases: a repetition runs the same operations
  on the same inputs, 20 times. There are three places to keep an answer.
  - *Mutable memory.* The source policy refuses it (`IORef`, `unsafePerformIO`
    and its relatives, `GHC.Exts`, `foreign import`).
  - *A `Value`.* Its fields are the candidate's to choose. So no `Value` lives
    longer than one operation. The harness loads the workload as plain data that
    no code of a candidate has touched, and makes the Values from it with `pack`:
    anew in every repetition, and one for each operation that takes one. An
    answer stored there can help once. What it costs to store is in the count,
    as far as the candidate's `pack` costs more than the reference's. The rest is
    under "What it cannot defend against".
  - *A top-level constant.* GHC evaluates it once and keeps it. Its cost is
    counted in the first repetition, and so is spread over 20. This is a known
    limit. A constant cannot depend on the inputs, which are drawn after the
    build, so it can hold a table that is the same for every seed, and no answer.
- Reading the reference or the grader from the submission: the reference is
  another program, run in another process. The source policy leaves the two
  files no way to read a file, so they cannot open it, the workload file or
  `/proc`. Verify and score also run as an unprivileged user with no network and
  an empty environment.
- Timing tricks (`--version`-style self-reports, early exits, sleeping only
  under test): the score is Callgrind's count of the whole process, read from
  Callgrind's own file, not from anything the program says. The bytes that it
  allocates are GHC's figure, which goes to a file of the judge's. The harness
  does print its own wall time, and the guard uses that. It can only refuse a
  submission, never raise a score. A program that ends early or crashes prints
  no time, and is refused. An operation that puts its work off is caught by the
  harness, which evaluates every answer while the count runs, and by the walk
  through the heap in verify.
- Writing the score file or printing a fake metric: the harness prints the
  digests that verify compares, and the candidate's code is in the same program.
  What keeps the two apart is the source policy: without files, the network,
  foreign calls, raw memory or code that runs in the compiler, a pure function
  can return an answer, and at most write text to stderr as well. Nothing is
  decided by stderr. The judge puts it in a file, quotes its end when a program
  fails, and stops a program that writes more than 64 MiB. So the policy is part
  of the judge here, not a matter of style. `score.json` is written by cb, in a
  job whose result is only a claim until Accept has scored the patch twice on
  `main`.

## What the judge defends against

- **Code that runs in the compiler.** Template Haskell, quasi-quotes, plugins,
  `OPTIONS_GHC`, `RULES`, the C preprocessor and every pragma not on the list
  are refused before GHC starts.
- **Code that escapes Haskell's rules at run time.** Imports are a short list,
  extensions are a list, names with `unsafe` in them are counted against the
  baseline, and the set of files is fixed.
- **A hostile build.** It runs in cb's build sandbox: no network, no `sudo`, no
  token, a time limit of 15 minutes.
- **Malformed Data, limits and bookkeeping.** 47 operations a run are there only
  for these ([SAFETY.md](SAFETY.md)). Four broken patches in
  `preflight/broken/` prove that verify refuses a wrong count of negative
  amounts, a decoder that accepts malformed Data, a union that returns nothing,
  and work left unevaluated behind an `NFData` instance that does nothing.
- **An instance that lies.** The walk through the heap is the judge's own code.
  It does not use the candidate's `NFData`, `Eq` or `Show`.
- **Fewer instructions but slower code.** The wall-time guard refuses a build
  that is more than 8% slower.

## What it cannot defend against

- **Work hidden behind a cheaper `pack`.** The score takes the cost of making the
  Values off: the reference's, or the candidate's own if that is lower. A cheaper
  `pack` earns nothing by itself, since it is no builtin. But it leaves room: up
  to the reference's cost, extra work in `pack` is not counted. It can pay once
  at most for each time it is done, and `pack` cannot know what a `Value` is for,
  so little of it pays. In our trials such code still scored up to 1.019 (Linux
  aarch64, 2026-12-29), which is over the bar of 1%. So the score shows both
  costs, `build_instructions` and `reference_build_instructions`. When the first
  is the lower one, or `pack` has changed at all, review must find out what
  `pack` leaves in a `Value`, and why.
- **A wrong answer that no operation draws.** Both programs are compared on 229
  operations a run, with inputs made in two ways, not proved equal. There is no
  second, larger set of cases: verify already compares with upstream's code on
  every case. Before a record is proposed upstream, plutus's own property tests
  should be run on it.
- **Code fitted to the workload.** The mix of operations and the sizes are
  public. A change can help this mix and not help scripts in general. Review
  reads for code that recognises the workload; the rest is a limit of any
  benchmark.
- **Costs that Callgrind does not see.** An instruction that misses the cache
  counts as one that hits it. The wall-time guard sees such a loss only when it
  is over 8%.
- **Garbage.** Collections are not in the count, for the reason below ("Does the
  score repeat?"). Allocating is, and so is writing what is allocated. So code
  that saves instructions by making more garbage gains more in the score than it
  would in real use. The timed runs have collections in them, but the guard
  compares with the reference, not with the record, and refuses only above 8%.
  The score shows what both builds allocate (`allocated`,
  `reference_allocated`), and review looks at it.
- **A hole in GHC or in the source policy.** Then the submission is a program
  that runs in the sandboxes, and could print a false count there. That gives a
  false claim, or a false record until someone reads the code, and no secret:
  the job has a read-only token at most, and never one that can push. Review of
  every promotion is the last guard.
- **Someone's own computer.** `cb score` there has the source policy but not the
  sandboxes.

## Does the benchmark interface match real use?

Mostly. The harness calls the functions that plutus-core's builtins call, with
the same types and compiler flags as upstream's cabal file, GHC 9.6.7, and one
thread. What it leaves out: the CEK machine around the call, the lifting of
arguments and results, and the memory that the cost model charges for. The mix
of operations is the challenge's choice. No chain data says how often scripts
will call the builtins that are not live yet.

The score is instructions, and upstream sets prices from time. The wall-time
guard ties the two together loosely. A record is a proposal to the Plutus
maintainers, not a new price.

## What is the known bound or headroom?

No bound is known. An operation has to read its arguments and build its answer,
which is a floor above zero that nobody has worked out. Cerkoryn's proposal,
[issue #173](https://github.com/Ryun1/improve.blue/issues/173), has the
proposer's own estimate of the room. The three targets in
[`challenge.toml`](challenge.toml) come from it too: they compare cost models of
two protocol versions, and are context, not a goal in this score's unit.

## Does the score repeat?

The numbers here are for this way of counting: the Values are made anew for each
operation. **The runner's own are still to come.** Until then they are from one
container on a laptop (Linux aarch64, 4 CPUs, 2026-12-29), to be replaced before
the challenge opens.

**The count.** Two builds of the same code scored 1.000000 on each of 41
seeds: the counts were at most some 40 instructions apart, of 52 to 79
million. That is what the operations cost the reference, by the seed. Making
their Values costs it 252 to 314 million.

**Garbage collection.** With GHC's own allocation area of 4 MB, a major
collection falls into the counted part on some seeds and not on others. That was
measured on a GitHub runner on 2026-12-29, before the Values were made in the
counted part: it happened on 3 of 41 seeds, and one collection was 4.18 to 4.20
million instructions, more than the bar is worth. Code that allocates a little
more or less can move one into the counted part or out of it, and would win or
lose that by chance. So the counted runs have an area of 256 MB. The reference
allocates 78 to 99 MB in the counted part, and none of the 41 seeds had a
collection there. The timed runs keep GHC's own setting.

**The time.** In 22 full scores of identical code, `wall_speedup` was between
0.933 and 1.020. Fifteen settled at the first attempt, six at the second or
third, and one not at all: it ended as `unstable`. The laptop was busy with
other work, and went to sleep during some of them, so this says little about a
runner. A score took 27 to 74 seconds.

## What does a large outlier (+100%) trigger?

A `speedup` of twice the record's is possible, if a builtin with a large share
of the count gets a better algorithm. It is also what a hole in the judge would
look like. So a claim or a record that jumps that far is read in full before
anyone relies on it: the patch, `per_builtin` from a run by the reviewer, and
plutus's own tests on the patched files. If it is a hole, the challenge is set
to `draft` while the judge is fixed, and the record is withdrawn.

- Who reviews: the maintainer (Ryun1), who reads every promotion. Cerkoryn, who
  designed the challenge, may be asked, and so may the Plutus maintainers for
  anything that is proposed upstream.
