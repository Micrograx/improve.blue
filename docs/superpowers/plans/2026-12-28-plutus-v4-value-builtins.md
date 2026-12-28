# plutus-v4-value-builtins Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** open a challenge for faster Haskell behind the Plutus V4 Value and Array builtins, with entries as patches like every other challenge here.

**Architecture:** `cb` learns to apply its Haskell source policy to patches. Scoring jobs unpack a pinned toolchain (GHC, built dependencies, a warm build), then compile each entry offline in `cb`'s build sandbox. The scaffold's judge and score stay.

**Tech Stack:** Rust (`cb`), Haskell (GHC 9.6.7, cabal 3.16), Python 3.12, Valgrind, bash, GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-12-28-plutus-v4-challenges-design.md`

## Global Constraints

- Start from `origin/main` at `6641e84` or later.
- Slug `plutus-v4-value-builtins`; `family = "perf"`, `direction = "maximise"`, `expr = "speedup"`, `min_improvement_bips = 100`, `[perf] blocks = 4`, `max_dispersion = 0.08`, `[haskell] src = ["plutus-core/src"]`, `status = "draft"` until Task 5.
- Editable: `plutus-core/src/PlutusCore/Value.hs` and `plutus-core/src/PlutusCore/Arrays.hs`, and no new files.
- Upstream pin: `IntersectMBO/plutus` @ `3aa9fa516d6a741bd9cf4eb286120101e9780160`.
- `[rust]` and `kit = "rust"` stay refused in patch mode.
- Never `actions/cache` for the toolchain. No new action, secret, workflow file or write permission.
- Tasks 2 to 5 follow Task 1 of the cost-redteam plan (`judge/test.sh`).
- No page calls this challenge post-quantum. Cerkoryn is credited as in the other plan.
- Nothing is pushed, released, merged, dispatched or posted without Ryan's word.

## Review Focus

1. A patch that breaks the source policy: refused at the gate, before anything compiles. Task 1, `gate_refuses_a_patch_that_breaks_the_haskell_policy`.
2. The same patch scored locally: refused with the same message, so nobody first learns it in public. Task 1, `score_from_work_applies_the_haskell_policy`.
3. The toolchain download fails or has the wrong hash: a warning and a build from source, never a half-unpacked toolchain. Task 2, `test_get_toolchain_refuses_a_bad_archive`.
4. A candidate that crashes or hangs only under Callgrind: refused, not `infra`. Task 3, `test_candidate_callgrind_failure_is_a_refusal`.
5. A build that needs the network inside the sandbox: caught before launch. Task 4, Step 3.

---

### Task 1: `cb` applies the Haskell policy to patches (builder repository)

**Files:**
- Modify: `crates/cb/src/patch.rs` (`materialise`), `crates/cb/src/challenge.rs` (`validate`), `crates/cb/src/preflight.rs:785-845`, `docs/pipeline.md:92-95`, `crates/cb/Cargo.toml` (0.6.5)
- Test: `crates/cb/src/{patch,patchgate,challenge}.rs`, `crates/cb/tests/patch_flow.rs`

**Interfaces:**
- Consumes: `haskellpolicy::check(base: &Path, cand: &Path, srcs: &[String]) -> Result<(), Vec<String>>`.
- Produces: `patch::materialise`, signature unchanged, returns the policy's errors, each prefixed `haskell policy: `, and removes `out`. The gate, landing, preflight, `cb score` (from `work/`, `--patch`, `--id`) and `record_tree` all go through it.

- [ ] **Step 1: Write the failing tests:**
  - `materialise_applies_the_haskell_policy`: a patch adding `import System.IO.Unsafe` returns an error starting `haskell policy: `, and `out` does not exist; one that only adds an `INLINE` pragma succeeds.
  - `gate_refuses_a_patch_that_breaks_the_haskell_policy`: replaces `a_patch_mode_challenge_with_a_source_policy_is_refused`.
  - `score_from_work_applies_the_haskell_policy`, in `patch_flow.rs`: `cb score` fails, and the challenge's build command never ran.
  - `patch_mode_refuses_source_policy_kits`: drop the `[haskell]` case, keep both Rust ones, and assert that a `[haskell]` patch-mode spec now parses.
- [ ] **Step 2:** Run `cargo test --locked -p cb haskell`. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement: run the check in `materialise` after the size checks, let `[haskell]` through `validate`, and have preflight's `haskell policy` row check the baseline against itself in patch mode (broken patches are already checked by `materialise`). Correct `docs/pipeline.md`.
- [ ] **Step 4:** Run `cargo test --locked`, `cargo clippy --locked --all-targets -- -D warnings` and `cargo fmt --check`. Expected: all pass.
- [ ] **Step 5: Commit** `cb: the Haskell source policy applies to patches; cb 0.6.5`. After the release, in this repository, run `scripts/dev/bump-cb.sh 0.6.5`, update the README's `cargo install` tag, and run `scripts/test/docs.test.sh` and the golden pages as `MAINTAINING.md` says for a `cb` bump. Then dispatch Preflight for each open challenge.

### Task 2: A pinned Haskell toolchain

**Files:**
- Create: `toolchains.pin`, `scripts/ci/get-toolchain.sh`, `scripts/ci/build-toolchain.sh`
- Modify: `.github/workflows/judges.yml`, `scripts/ci/{score,check-challenges,preflight}.sh`, `scripts/dev/publish-judge.sh`, `MAINTAINING.md`
- Test: `scripts/test/ci-scripts.test.sh`, `scripts/test/fixtures/workflows/good/judges.yml` (byte-identical to the workflow)

**Interfaces:**
- Produces: `toolchains.pin` lines `<slug> <key> <sha256>`, as in `judges.pin`; asset `toolchain-<slug>-<key>.tar.zst`, under GitHub's 2 GiB asset limit; `get-toolchain.sh SLUG`, which unpacks it to `$HOME/.cache/cb-<slug>/`. The path is fixed because GHC's package database stores absolute paths. The directory holds `ghc/`, `cabal/`, `lib/` (static C libraries), `plutus/` (the clone with `dist-ref` and a warm `dist-cand`) and `KEY`.
- `key`: the first 16 hex digits of the sha256 over `setup.sh`, `build.sh`, `packages.txt`, `harness/` and `baseline/`.

- [ ] **Step 1: Write the failing tests**, modelled on the `get_judge` ones: `test_get_toolchain_unpacks_the_pinned_archive`, `test_get_toolchain_refuses_a_bad_archive` (wrong hash; truncated; the target directory must not exist afterwards), `test_get_toolchain_without_a_pin_does_nothing`, `test_get_toolchain_keeps_an_existing_directory` (same `KEY`: nothing downloaded), `test_score_gets_the_toolchain_first`.
- [ ] **Step 2:** Run `bash scripts/test/ci-scripts.test.sh toolchain`. Expected: FAIL.
- [ ] **Step 3:** Implement. The hash is compared before anything reads the archive. Unlike a judge's, this archive holds symlinks (GHC's own), so it is trusted by its hash alone; say so in the script's header. Unpack beside the target, then rename. Any failure warns and exits 0.
- [ ] **Step 4:** `judges.yml` also runs `build-toolchain.sh` when the challenge has `packages.txt`, and uploads the archive as a second artifact; `publish-judge.sh` publishes and pins it the same way.
- [ ] **Step 5:** Run `bash scripts/test/ci-scripts.test.sh`, `bash scripts/test/workflows.test.sh` and `shellcheck -S warning scripts/ci/*.sh scripts/dev/*.sh` side by side. Expected: all pass.
- [ ] **Step 6: Commit** `ci: scoring jobs can start from a pinned Haskell toolchain`.

### Task 3: The challenge in patch mode

**Files:**
- Create: `challenges/plutus-v4-value-builtins/` from the scaffold: `challenge.toml`, `setup.sh`, `build.sh`, `packages.txt`, `harness/`, `baseline/`, `cost-model/`, `judge/{judge.py,test.sh,tests/}`, `verifier/run`, `bench/run`, `preflight/broken/*.patch`

**Interfaces:**
- Consumes: `cb` 0.6.5; `get-toolchain.sh`'s directory.
- Produces: `[submissions] editable = ["plutus-core/src/"]`, `max_patch_bytes = 262144`, `max_tree_bytes = 262144`; `[build_sandbox] writable = ["~/.cache/cb-plutus-v4-value-builtins"]`, `outputs = [".bin/candidate"]`.

- [ ] **Step 1:** Import the scaffold. Leave out `candidate/`, `verifier/policy_check.py`, the mock evaluator and `mock_variants.json`. Turn the four broken directories into `off-by-one.patch`, `partial.patch`, `constant.patch` and `lazy-thunk.patch` with `diff -u`, keeping their contents.
- [ ] **Step 2: Write the failing tests** in `judge/tests/`: `test_candidate_callgrind_failure_is_a_refusal` and `test_reference_callgrind_failure_is_infra` (a fake binary that exits 1 only under Callgrind), and `test_candidate_callgrind_timeout_is_a_refusal`.
- [ ] **Step 3:** Implement in `_callgrind_ir`: a failure of the candidate's binary is a refusal, the reference's is `InfraError`. Lower its timeout from 1,800 s to 300 s, so one run cannot use up Submission's 45 minutes.
- [ ] **Step 4:** Point `setup.sh` and `build.sh` at the toolchain directory's `ghc`, `cabal` and `lib`. With no toolchain there, `setup.sh` builds one, as the scaffold does. Link the C libraries statically, so the binaries run as `nobody`.
- [ ] **Step 5:** Run `judge/test.sh`. Expected: OK.
- [ ] **Step 6: Commit** `plutus-v4-value-builtins: Cerkoryn's scaffold in patch mode`.

### Task 4: Preflight and timings on a runner

- [ ] **Step 1:** Run `cb preflight plutus-v4-value-builtins` on Linux x86_64. Expected: `ready`, with the four broken patches refused.
- [ ] **Step 2:** Turn Cerkoryn's trial optimisation into a patch, if they will share it, and score it with `--against-record`. They measured 1.173x; expect a ratio over 1.01 and `guard = "pass"`. Otherwise use a single-pass `keepPolicies`.
- [ ] **Step 3:** With network access removed, run `build.sh` from the unpacked toolchain. Expected: success, compiling only what the patch changed.
- [ ] **Step 4:** Time setup, build, verify and bench from the score log. Submission's total must be at most 27 of its 45 minutes, and Accept's (which also builds and scores the record) at most 45 of its 75, the 0.6 rule in `MAINTAINING.md`. If either is over, bring the numbers to Ryan before raising a limit.
- [ ] **Step 5:** Give it a `ci.toml` with `preflight = "manual"` and the reason, and add a leg to CI's matrix: nine challenges, nine legs, the most `check-challenges.sh` accepts.
- [ ] **Step 6: Commit** `plutus-v4-value-builtins: timings and CI`.

### Task 5: Docs and launch

- [ ] **Step 1:** Write the docs, `SECURITY.md` entry and README row as in the other plan's Task 6. `RULES.md` lists what the Haskell policy refuses. `SECURITY.md` says this challenge compiles submitted Haskell, in which sandbox.
- [ ] **Step 2:** Run `scripts/test/docs.test.sh` and `PATH="$PWD/.cb/bin:$PATH" WEB_REQUIRE_CB=1 node --test "web/test/*.test.*"` side by side, and look at the page. Expected: all pass.
- [ ] **Step 3:** With Ryan's word for each: open the draft pull request with Cerkoryn as reviewer, merge, publish and pin the toolchain, dispatch Preflight, record the baseline, then open the challenge and reply on #173.
