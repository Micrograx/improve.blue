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
  on the same inputs. The language gives pure code no place to remember an
  earlier call, and the source policy refuses the ways around that (`IORef`,
  `unsafePerformIO` and its relatives, `GHC.Exts`, `foreign import`). What a
  `Value` may carry is another matter. The inputs are made before the count
  starts, with the candidate's own `insertCoin`, so work done there is not
  counted. The same function is scored 28 times, and its answers are checked
  for unevaluated parts, which makes this a poor trade in the open. Doing it on
  purpose is against the rules, and review looks for it
  ([RULES.md](RULES.md), "What review checks").
- Reading the reference or the grader from the submission: the reference is
  another program, run in another process. The source policy leaves the two
  files no input or output, so they cannot open it, the workload file or
  `/proc`. Verify and score also run as an unprivileged user with no network and
  an empty environment.
- Timing tricks (`--version`-style self-reports, early exits, sleeping only
  under test): the score is Callgrind's count of the whole process, read from
  Callgrind's own file, not from anything the program says. The program does
  print its own wall time, and the guard uses that. It can only refuse a
  submission, never raise a score. A program that ends early or crashes prints
  no time, and is refused. An operation that puts its work off is caught by the
  harness, which evaluates every answer while the count runs, and by the walk
  through the heap in verify.
- Writing the score file or printing a fake metric: the harness prints the
  digests that verify compares, and the candidate's code is in the same program.
  What keeps the two apart is the source policy: without input and output,
  foreign calls, raw memory or code that runs in the compiler, a pure function
  can only return an answer. So the policy is part of the judge here, not a
  matter of style. `score.json` is written by cb, in a job whose result is only
  a claim until Accept has scored the patch twice on `main`.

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

- **A wrong answer that no operation draws.** Both programs are compared on 229
  operations a run, not proved equal. There is no second, larger set of cases:
  verify already compares with upstream's code on every case. Before a record is
  proposed upstream, plutus's own property tests should be run on it.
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

Ten scores of identical code, each with a fresh seed, one after the other on one
GitHub runner (Intel Xeon 6975P-C, 4 CPUs, 2026-12-29), with the 4 MB allocation
area described below. The true answer is 1:

| # | `speedup` | `wall_speedup` | spread of times, yours / reference | between blocks | guard | tries | seconds |
|---|---|---|---|---|---|---|---|
| 1 | 0.999979 | 1.0039 | 0.0040 / 0.0018 | 0.0040 | pass | 1 | 15.6 |
| 2 | 1.000121 | 1.0004 | 0.0060 / 0.0037 | 0.0112 | pass | 1 | 15.8 |
| 3 | 0.999896 | 1.0003 | 0.0033 / 0.0048 | 0.0050 | pass | 1 | 15.1 |
| 4 | 0.999923 | 0.9987 | 0.0024 / 0.0027 | 0.0078 | pass | 1 | 16.1 |
| 5 | 1.000061 | 1.0017 | 0.0016 / 0.0033 | 0.0048 | pass | 1 | 16.1 |
| 6 | 0.999941 | 0.9994 | 0.0016 / 0.0011 | 0.0027 | pass | 1 | 15.3 |
| 7 | 1.000158 | 1.0046 | 0.0027 / 0.0085 | 0.0092 | pass | 1 | 15.6 |
| 8 | 1.000066 | 1.0033 | 0.0013 / 0.0066 | 0.0111 | pass | 1 | 15.4 |
| 9 | 0.999927 | 1.0019 | 0.0056 / 0.0032 | 0.0087 | pass | 1 | 15.5 |
| 10 | 0.999992 | 1.0010 | 0.0023 / 0.0025 | 0.0068 | pass | 1 | 16.0 |

The score moved by at most 0.016%, and the bar is 1%. What is left is mostly the
start of the program, which takes a few thousand instructions more or less each
time. That does not grow with the work: in eight counts each of the reference
on one workload (Linux aarch64, 2026-12-29), the largest difference was 6,895
instructions with no repetitions, 3,617 with 1, 2,826 with 20 and 1,459 with
60. Twenty repetitions are about 61 million instructions.

The largest spread the guard saw was 1.1%, and its limit is 8%. The ten scores
are from one machine: another model of CPU may spread the times more.

**Garbage collection.** Those ten scores were made with GHC's own allocation
area of 4 MB, and could not show one thing. On the same runner, with seeds 0 to
39 and 106 and identical code, 3 of 41 seeds had a major collection in the
counted part. Both builds had it on the same seeds, so all 41 scores were between
0.999874 and 1.000148. But one such collection was 4.18 to 4.20 million
instructions, of a count of 38 to 63 million: 7 to 11%. Code that allocates a
little more or less can move one into the counted part or out of it, and would
win or lose that by chance. A minor collection was 0.02 to 0.06 million.

So the counted runs now have an area of 256 MB, and no collection falls in the
counted part. Over the 41 seeds the 20 repetitions allocate 16.7 to 23.8 MB; three
times the most is still 68 MiB. With the new area, on Linux aarch64, none of the
seeds 0 to 199 had a collection there, and four scores of identical code were
between 1.000006 and 1.000072. The timed runs keep GHC's own setting.

One score of identical code is not explained. It was 1.0226, with the 4 MB area,
in a container on a busy laptop that also slept during the run (Linux aarch64,
2026-12-29). The difference was less than one major collection.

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
