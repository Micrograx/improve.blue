# How plutus-v4-value-builtins is scored

One number decides: how many times fewer instructions your build needs than
the reference, for the same operations.

```text
speedup = reference instructions ÷ your instructions        (higher wins)
```

The baseline scores about 1.0, because it is the reference's own code.

## The workload

Each score draws a fresh seed and makes 182 operations from it:

| Operations | Count |
|---|---|
| `insertCoin` | 28 |
| `unionValue` | 20 |
| `scaleValue` | 16 |
| `keepPolicies` | 14 |
| `dropPolicies` | 16 |
| `lookupCoin` | 16 |
| `valueContains` | 8 |
| `policies` | 8 |
| `assetCount` | 8 |
| `valueData` | 8 |
| `unValueData` | 16 |
| `multiIndexArray` | 16 |
| reading the bookkeeping of a Value | 8 |

The counts are the same on every run. The policies, the token names, the
amounts and the choice of operands are drawn from the seed.

- **Values** have 4 to 48 policies with up to 8 tokens each. Four larger ones
  are the same on every run: 8, 32, 128 and 256 policies with 4 tokens each.
  Four look like a wallet's, with lovelace and 4 to 48 other policies.
- **Arrays** have 256 byte strings of 16 bytes. `multiIndexArray` reads 4 to
  512 of them at a time.

The operations are not weighted: one that needs many instructions counts for
more than one that needs few. `CB_PER_BUILTIN=1` shows the split
([SUBMITTING.md](SUBMITTING.md), step 3).

## Counting

Valgrind's Callgrind counts the instructions of a whole run of the program
(`Ir`). The judge runs each build twice: once with 20 repetitions of the 182
operations, and once with none. The difference is what the operations cost,
without starting the program and reading the workload.

```text
instructions = Ir(20 repetitions) - Ir(0 repetitions)
```

Every answer is evaluated while the judge counts: a `Value` with its
bookkeeping, and everything else in full.

**Allocating memory is in the count. Garbage collection is not.** The counted
runs have an allocation area of 256 MB (GHC's `-A256m`), and the counted part
starts right after a collection. The reference allocates about 20 MB there, so
no collection falls inside it. With GHC's own setting, 4 MB, a major collection
would fall inside it on some seeds and not on others. One costs 7 to 11% of the
count, so it would decide more than your code does. If your build allocates more
than about ten times what the reference does, collections can happen again, and
then they count.

`allocated` and `reference_allocated` show the bytes that both builds allocate
in the counted part. They rank nothing, but review looks at them.

Ten scores of identical code on one runner were between 0.999896 and 1.000158
([THREAT_MODEL.md](THREAT_MODEL.md), "Does the score repeat?").

## The wall-time guard

Fewer instructions do not always mean less time. So the judge also times both
builds, without Callgrind. The time is never ranked, but a build that is
clearly slower is refused.

- After one run of each to warm up, it makes 4 blocks of 4 runs. Each block has
  two runs of the reference and two of yours, in mirrored order.
- One run does the 182 operations 600 times.
- `wall_speedup` is the geometric mean of the blocks' ratios.
- If the times of one build, or the blocks, differ by more than 8%, the
  measurement is unstable. The judge tries up to 3 times and takes the first
  stable one.
- These runs use GHC's own memory settings, so garbage collection is in the
  time. A build that makes much more garbage is refused only if that makes it
  more than 8% slower than the reference.

| `guard` | Means | Result |
|---|---|---|
| `pass` | stable, and `wall_speedup` is at least 0.92 | scored |
| `regressed` | stable, and `wall_speedup` is under 0.92 | `rejected` |
| `unstable` | no stable measurement in 3 tries | `infra_failed`: nobody's fault, run it again |

## The bar

A new record must beat the current one by at least 1%
(`min_improvement_bips = 100`). On `main`, your build and the record's are
scored on the same seed, in the same job, and your `speedup` divided by the
record's must be at least 1.01.

## From pull request to record

| Step | Where | What happens | Called |
|---|---|---|---|
| 1 | your pull request | The Submission workflow gates it (one patch file, editable paths, an unused id, within the limits, the source policy), then builds, verifies and scores it once | a **claim** |
| 2 | your pull request | The Comment workflow posts the refusal or the score | |
| 3 | `main` | A valid claim is gated again against `main` and committed with you as its author; the pull request is closed, not merged | **landed** |
| 4 | `main` | The Accept workflow scores it twice more with fresh seeds, beside the record | |
| 5 | `main` | Both runs clear the bar: **promoted** | the **record** |

Every valid patch lands, whether or not it beats the record. A claim that
barely clears the bar on the pull request can miss it on `main`, because the
operands differ: aim past it.

## Verdicts

Checked in this order:

- `infra_failed`: a run failed for infrastructure reasons (the guard was
  `unstable`, for example), or the two runs split on the bar. The patch stays
  on `main`, Accept tries again, and after three such verdicts the maintainer
  looks.
- `rejected`: a run rejected the patch (for example, it failed verify on a new
  seed). Its patch file is deleted from `main`, and its id can't be used again.
- `promoted`: both runs beat the record by at least 1%. It is the record.
- `valid_not_promoted`: valid, not past the record. It stays on `main`,
  credited.

## Shown, never ranked

- `instructions` and `reference_instructions`: the two counts.
- `allocated` and `reference_allocated`: the bytes that the counted operations
  allocate.
- `wall_speedup`, and what the guard saw: `wall_rel_mad_candidate`,
  `wall_rel_mad_reference` (how far each build's times spread),
  `wall_cross_block` (how far the blocks differ), `wall_attempts` and `guard`.

The score is not a price. What a builtin costs on chain comes from Plutus's own
benchmarks and cost models, and from a protocol update.
