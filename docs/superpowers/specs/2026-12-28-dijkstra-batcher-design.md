# dijkstra-batcher: design

Status: **not built.** On 2026-12-28 it failed the go / no-go set below: the best strategy found
saves 2.4% where 8% was needed (see "Result"). This page keeps the design, the byte model and the
measurements for a later Dijkstra challenge. The sections before "Result" describe the challenge as
it was planned. The judge's core, the second checker and the strategies are not in this repo.
It would not have been post-quantum: an exception to the site's usual rule.

## Why

Dijkstra (protocol version 12) changes what a good UTxO selector does. Change can go to the
wallet's own account instead of a UTxO (CIP-159), other people's signed sub-transactions can be
carried in one transaction (CIP-118), and small payments can go to accounts below min-ada.
The question for this challenge: **given a stream of requests with deadlines, how little ADA can
an operator spend serving them all?**

A single wallet paying one transaction at a time was rejected. In a simulation of ADA-only wallets
(2026-12-28, 48 scenarios, 8 payment keys), "put change in the account" cost 36.04 ADA in fees
against a floor of 35.15, so a simple rule left at most 2.5%. About 88% of the fees were the fixed
0.155 ADA per transaction, which only batching can reduce. This says nothing about wallets with
tokens: there the room was only bounded, loosely, at 20.4% (8 scenarios, largest-first against each
payment's own bytes), and how much of it a strategy can reach was not measured.

## Goals, non-goals, anti-goals

- Goal: one deterministic number, on transactions the Dijkstra ledger would accept.
- Goal: strategies that could move into a real batcher or SDK: online, bounded compute.
- Non-goals: scripts, guards, collateral, reference inputs, fee-token prices, matching markets,
  mempool contention, privacy, Leios.
- Anti-goal: a score a trivial rule nearly maximises. See "Go / no-go".

## The game

A **scenario** has `ROUNDS` = 200 rounds. In each round the judge gives the solver the new events;
the solver answers with 0 to 4 transactions, applied in order.

The operator has 4 payment keys and one stake key (its hash is different from every payment
key's). Its addresses are 57-byte base addresses (`0x01 ‖ payment hash ‖ stake hash`). It has one
registered account (`0xe1 ‖ stake hash`, 29 bytes) that holds ADA only.

Events:

- **deposit**: UTxOs arriving at the operator's addresses, some with tokens; or ADA arriving in
  the account.
- **payment**: a request with 1 to 3 parts and a deadline. A part is either an output (address,
  value) or a direct deposit (somebody else's account, lovelace), which may be below min-ada.
- **intent**: somebody else's signed sub-transaction as raw CBOR, with a deadline, its inputs'
  total value and its outputs' total value. The difference, per asset, can be positive (the batch
  gains it) or negative (the batch must supply it). It is carried byte for byte or not at all.

Every request should be served in a transaction of a round from its arrival to its deadline
inclusive, whole, and once. A request that is not costs `MISS` = 5 ADA. Because all requests are
to be served, the value that flows through the operator is the same for every solver; only cost
differs, so no token needs a price.

A solver's **transaction**: own inputs (at least 1), payments served, intents carried, change
outputs (operator key index 0..3, value), an account deposit (0 or more), an account withdrawal
(0 or more), and the fee.

Validity:

1. Every input is an operator UTxO that existed at the start of the round and is unspent. Change
   made in a round is spendable from the next round.
2. Withdrawals in a round total at most the account balance at the start of the round (after that
   round's deposit events). Own account deposits count from the next round. This is stricter than
   the ledger, never looser.
3. Per asset: inputs + withdrawal + intents' inputs = payment parts + intents' outputs and direct
   deposits + change + account deposit + fee. Nothing is minted. Account amounts are ADA.
4. `size <= 16384`; `fee >= 44 * size + 155381`; every change output has
   `lovelace >= (160 + output size) * 4310` and `value size <= 5000`.
5. Requests are known, live and unserved; nothing appears twice.
6. Token quantities in change are above 0, and no policy map is empty (the ledger cannot decode
   either). A zero account deposit or withdrawal in a reply means "none": the key is left out.

An invalid reply disqualifies the submission: it is not scored. A missed request only costs.

## The byte model

`size = len(body) + len(witness_set) + 2`: the ledger's `sizeTxForFeeCalculation` adds one byte for
the null auxiliary data and one for the outer array. (Mainnet transaction `ab8da953…58ebc` has body
183 and witnesses 104, size 289, and paid exactly 44 * 289 + 155381.) Every byte of a carried
intent counts, since it is inside the body. Definite lengths, shortest integers:

- `body = {0: inputs, 1: outputs, 2: fee, ?5: {account: withdrawal}, ?23: [sub-transactions],
  ?25: {account: amount}}`, keys ascending. An input is `[txid(32), index]`. Sets are plain
  arrays (the CDDL allows tag 258 or none).
- An output is `[address, value]`; a value is a bare coin, or `[coin, {policy: {name: qty}}]` with
  shorter keys first, then bytewise.
- Direct deposits to one account in one transaction are one entry with the sum. The key is
  present only when there is at least one entry; amounts are above 0.
- `witness_set = {0: [[vkey(32), signature(64)], ...]}`, one per distinct payment key among the
  inputs, plus one for the stake key when there is a withdrawal. Intents carry their own.

Source: cardano-ledger `ee2f709`, `eras/dijkstra/impl` (`cddl/data/dijkstra.cddl`, `UTxO.hs`,
`Rules/Utxo.hs`, `Rules/Entities.hs`). Parameters: mainnet, epoch 676.

## The score

    cost = fees + 5 ADA * missed + leave
    leave = 44 * (37 * own UTxOs left + 101 * distinct keys among them + 139 if the account is not empty)
    score = sum of cost over the scenarios / number of requests        lovelace per request, minimise

`leave` is what the leftovers would add to a later transaction, so ending with crumbs is not free.
All arithmetic is integer until the final division. Same seed, same submission: same score.

## The generator

Fresh seed per run; a SHA-256 counter-mode stream per scenario. Arrival rates change during a
scenario (quiet, normal, burst). Deadlines are mixed: some urgent (0 to 1 rounds), most 3 to 15,
some 20 to 40, clamped to the last round. Tokens: 5 to 20 policies, fungibles and NFTs, bundles;
operator deposits arrive fragmented across keys. Request inputs, addresses and signatures are
random bytes, inside well-formed fields.

What the generator guarantees, because the ledger checks it and a solver cannot influence it:

- every output, in payments and in intents, meets min-ada and the 5000-byte value limit;
- addresses have a valid header, length and network 1; accounts are 29 bytes with header `0xe1` or
  `0xf1`, and count as registered;
- an intent's body has only keys 0, 1 and optionally 25; it has at least one input; every outpoint
  is distinct across all intents and the operator's wallet; its witnesses match its inputs' keys in
  number; it mints nothing and requires no guards. Its deadline is a service deadline and is not
  written in the body.

The generator keeps a conservative reserve per asset: a request is only drawn if it
can be funded from deposits that have arrived and intents whose deadline has passed, less all that
has been asked, with a fee allowance. So a solver that serves everything is never short in total.

The exact numbers are set by the go / no-go work and then frozen in the judge.

## Submissions

A patch to `baseline/src/` (Rust, one crate, no dependencies). `build.sh` calls the pinned `rustc`
directly for `wasm32-unknown-unknown`: no cargo, no build script, no proc macro. The judge runs
the module in an interpreter (`wasmi`) with fuel metering, so results are the same on every
machine, and there is no native code to sandbox at run time. A module may import nothing. Memory
and fuel are capped per scenario; running out, trapping or an unparseable reply disqualifies.

`baseline/sdk/` is frozen: it parses rounds, encodes replies and has the size model, so that
entries are about strategy. It is written separately from the judge's model, and a differential
test holds the two equal.

## Checking the judge

What was built was checked on 2026-12-28:

- A second byte model and validator in Python, written from this document and not from the Rust.
  On 4,500 generated cases (seeds 90017 to 90019, half of them invalid) both gave the same verdict,
  size, least fee and body bytes.
- A local network of cardano-node 12.0.1 at protocol version 12. Of 51 transactions it accepted 21
  and refused 30, and the Python checker agrees on all 51. They cover the least fee and one lovelace
  under it, the 16384 and 5000-byte limits, change to the account, withdrawals, and batches of 1 and
  3 sub-transactions. Not covered: more than 3 sub-transactions, sub-transactions with deposits of
  their own, transactions written by the judge itself, and mainnet, which is not on version 12.

Not done: the WebAssembly host, the SDK, the baseline as a submission, and broken submissions.

## Go / no-go (fixed before any strategy was run)

Strategies are tuned on some seeds and compared on others. Go only if all hold:

1. The best strategy found costs at least 8% less than the baseline. The baseline is
   `first-deadline/largest/utxo`: wait for the first deadline, then send everything, largest-first,
   change to a UTxO. (Fixed on 2026-12-28 before any other strategy was run. The weaker
   `at-once` rules cost almost three times as much, so passing against them would show nothing.)
2. The best costs at least 3% less than the best *simple* rule. Simple rules: send at once; wait
   for the first deadline then send everything; send when full; each with largest-first or
   smallest-sufficient inputs, and with change to a UTxO or to the account.
3. Over 5 seeds, the best strategy beats the best simple rule on every one.

If they do not hold, the generator may be changed twice, for reasons of realism that are written
down here. After that the answer is no-go, and it is reported as such.

### Result, 2026-12-28: no-go as designed

Two authors worked separately, one on planning rules and one on search. They tuned on seeds 1 to
10; both were then rerun on seeds 70001 to 70005, which neither had seen. Mean lovelace per request,
16 scenarios a seed, no misses:

| Strategy | Score | Below the baseline |
|---|--:|--:|
| Baseline, also the best simple rule | 22162 | |
| Planning rules | 21850 | 1.4% |
| Search | 21619 | 2.4% |
| Estimated floor, not a proof | 19954 | 10.0% |
| Lower bound | 19397 | 12.5% |

The estimated floor assumes that token amounts never happen to cancel out exactly. The lower
bound does not.

Conditions 1 and 2 fail; 3 holds. On seeds 101 to 105 a plan that sees the future saved 5.0%. The
baseline already sends the fewest transactions, and 83% of its cost is the fixed fees and the
requests' own bytes.

What would give room, tried without changing the generator:

- **More traffic: no.** The share of the cost that is neither fixed fee nor request bytes falls from
  17% to 10% at 4 times the requests and 8% at 12 times (2 seeds, 4 scenarios each).
- **More kinds of token: yes.** With 40 to 120 policies instead of 5 to 20, the search was 15.1% and
  13.7% below the best simple rule on seeds 70001 and 70002. Moving tokens that no request touches to
  a second change output, the obvious simple rule, changed the score by under 1%.

**The generator was not changed to have more kinds, because realism does not ask for it.** In 1.9
hours of mainnet (360 blocks, 2760 transactions, 2026-12-28), 18 owners sent at least 10
transactions and paid at least 5 others. Their median was 5.5 policies seen in their transactions
and 4 held; 1 of the 18 was at 40 or more seen, and 3 held (66, 149 and at least 377). It is one short
sample, but it does not make 40 to 120 typical.

**Decision:** stop here. The aim is to optimise for most wallets, and this challenge models a busy
operator, not a wallet. A deliberately token-heavy operator can be a separate challenge. It should
say that it is a hard case, and pass the same test on new seeds first.

**Still open: ordinary wallets with tokens.** Of 200 staking wallets picked at random from those that
sent one or two transactions in the same window, half held no tokens, a quarter held 7 or more policies, and
12% held 40 or more. A challenge about one wallet with tokens was not tested here.

## Approaches considered

- **Single wallet, one payment at a time**: rejected, see "Why".
- **Multi-axis map like `coin-select`**: improve.blue's site refuses research challenges.
- **Native binaries in a sandbox** (the C kit): much more judge to trust, Linux only, timing noise.
- **Batcher, one score, WebAssembly**: chosen.
