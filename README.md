# VerdictMarket

An AI-adjudicated, parimutuel prediction market for [GenLayer](https://www.genlayer.com/) — a single, self-contained Intelligent Contract (`contracts/verdict_market.py`, ~2,200 lines including full docstrings and design-rationale comments) submitted as a reusable contract primitive.

**Deployed instance (Studionet):** [`0x2b6A04D59573bc17B21eCba1969CdB72F3EF84C3`](https://studio.genlayer.com)

## What it is

VerdictMarket lets anyone deploy a prediction market around a real-world, web-verifiable question ("Who won match X?", "Did event Y happen by deadline D?"), take pari-mutuel GEN stakes on the possible outcomes, and have the market resolve **itself** — no oracle multisig, no centralized API, no trusted reporter — by:

1. Fetching the page(s) that describe the real-world result (`gl.nondet.web.render`).
2. Asking an LLM to extract a structured verdict from that evidence (`gl.nondet.exec_prompt`).
3. Requiring GenLayer's validators to agree on the **decision** encoded in that verdict — not the raw page content or the model's prose — via a custom Equivalence Principle validator (`gl.vm.run_nondet_unsafe`).
4. Only after that consensus verdict is deterministically agreed upon, moving GEN that was held in escrow.

It goes well beyond the toy `PredictionMarket` example in the GenLayer docs (a single boolean football-score fetch, no staking, no escrow, no dispute path) by adding a full pari-mutuel staking pool, a **bonded AI re-adjudication ("appeal") tier**, pull-based payout claiming, protocol fees, a hard-expiry refund safety valve, and an on-chain audit log — the things a market needs to actually hold other people's money safely. This makes it a genuinely reusable primitive (sports/election/macro forecasting markets, "did the bounty ship" markets, "did the SLA get met" markets), not a one-off demo.

| Requirement | How it's satisfied |
|---|---|
| Non-deterministic | Web fetch + LLM call inside `_run_verdict`, isolated in nondet closures |
| Consensus verdict | `gl.vm.run_nondet_unsafe` with a bespoke validator — never `strict_eq` on LLM output |
| Escrow | All stakes held in the contract's own GEN balance from `place_stake` until a final, consensus-approved verdict authorizes payout/refund |
| Web fetch/access | The market's entire reason to exist: reading a live web page and turning it into an on-chain fact |

## Lifecycle

```
deploy()   ← no arguments; config is hardcoded DEFAULT_* constants in the contract
    │
    ▼
  OPEN ─────────────────────────────────────────────────► CANCELLED
    │ place_stake() while betting_deadline not reached      (creator, pre-resolution)
    ▼
(betting_deadline passes)
    │
    │ request_resolution()  ← non-deterministic AI verdict #1
    ▼
┌─────────────────────┬───────────────────────┬─────────────┐
│                      │                       │             │
AWAITING_RESOLUTION  RESOLVED_PROVISIONAL     INVALID
(event not finished   (verdict reached,       (AI says the event
 yet — retry later)    inside dispute window)  never happened / voided)
    │                      │                       │
    │ retry                │ dispute_resolution()  │
    │ request_resolution() │ ← bonded, stricter    │
    ▼                      │   AI re-adjudication  │
(loops back up)            ▼                       │
                      RESOLVED_FINAL ◄─── finalize_market()
                      (outcome locked,      (no dispute raised,
                       claims open)          dispute window elapsed)
                           │                       │
                           ▼                       ▼
                      claim_payout()          claim_payout()
                      (winners: stake +       (everyone: full
                       pro-rata share of       refund of stake)
                       losing pool; losers
                       forfeit stake)
```

A safety valve, `force_refund_if_stale`, is available at every non-terminal stage: once `hard_expiry_ts` passes with no final resolution, anyone can void the market and open full refunds — GEN can never be locked forever by an unresponsive resolution source or an abandoned market.

## How consensus is used (the important part)

- **`strict_eq` is never used on anything an LLM touched.** Every AI verdict goes through `gl.vm.run_nondet_unsafe` with a purpose-built validator (`_run_verdict` → `leader_fn` / `validator_fn` in the contract). This sidesteps the single most common cause of permanently stuck ("undetermined") Intelligent Contract transactions.
- **Decision compared exactly, confidence compared with tolerance.** The validator requires the leader and each validator to agree *exactly* on which outcome the evidence supports, but allows the reported confidence scores to differ within a small band (`CONFIDENCE_TOLERANCE`). This follows the docs' guidance to "compare the decision, not the reasoning" — confidence is a noisy self-assessment even when the underlying judgment is identical.
- **Errors rotate leaders, they don't lock in garbage.** If the leader's web fetch or LLM call fails or returns unparseable output, the validator disagrees rather than accepting a broken result, which drives GenVM to rotate to a new leader (see `_normalize_verdict`, `validator_fn`).
- **Storage/nondet discipline.** Every non-deterministic closure only closes over plain values copied out of `self` *before* the closure is defined; no nondet closure ever touches storage, calls another contract, or emits a message. All of that happens only after `run_nondet_unsafe` returns.
- **Dispute bonds are punitive and market-funded.** A failed dispute's bond isn't burned or sent to the creator — it's added to the *winning* outcome's payout pool, becoming extra profit for the participants who staked correctly, funded by the challenger who was wrong.
- **Prompt-injection surface is minimized.** The only free-form text that ever reaches the LLM prompt is the creator's own `question`/`resolution_criteria` (fixed once at deploy time) and the fetched page's text, always presented as clearly fenced, inert data. Bettors placing stakes only ever supply an integer outcome index — they cannot inject prompt text at all.

Full design rationale (7 numbered decisions, including why payouts are pull-based rather than push-based, and why the file avoids floating-point money math) is documented in the module docstring at the top of `contracts/verdict_market.py`.

## Two real bugs this submission found and worked around

Rather than trust the docs' code snippets blindly, this contract was checked against the **actual pinned SDK build** (`py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6`, which resolves to SDK build `v0.3.0-rc7`) using the real, pip-installable `genvm-linter` and `genlayer-test` tools — not just static reading of the documentation. That process surfaced two genuine, reproducible SDK issues worth flagging to other builders:

1. **Overriding `__receive__` or `__handle_undefined_method__` breaks `get_schema()` on this SDK build.** The docs (`features/special-methods`) instruct you to override these two hooks with a `@gl.public.write` / `@gl.public.write.payable` decorator. But this SDK's `genlayer/py/get_schema.py` builds the deployed ABI by collecting every `@gl.public.*`-decorated method and then raises `TypeError("public method names should not start with '__'")` for any of them — and its one exemption (`__on_errored_message__`) was never extended to cover the other two. **Overriding either hook deterministically crashes schema generation on deploy** — this is a concrete, reproducible cause of GenLayer Studio's "could not load schema" error. This contract deliberately does **not** override either method; see the long comment in the "SPECIAL METHODS" section of the contract for the full trace (exact file/line references into the SDK source).
2. **`DynArray[T]()` cannot be constructed directly at runtime** — it unconditionally raises `TypeError: this class can't be instantiated by user`. Storage fields of type `DynArray[T]` (and `TreeMap[K, V]`) are already zero-initialized to an empty collection the moment the contract is allocated, *before* `__init__` runs, so the correct pattern is to append straight into the field, never to reassign it. This is not obvious from the docs' code snippets and only surfaced by actually running the constructor — a purely static lint/typecheck pass does not catch it, since it never executes the code.

Both are called out explicitly, in place, in the contract's comments, so future readers don't have to rediscover them the hard way.

## Verification performed

This contract was not just written against the docs — it was checked with the real, official GenLayer tooling:

```bash
pip install genvm-linter genlayer-test

genvm-lint check contracts/verdict_market.py     # ✓ Lint passed (3 checks); ✓ Validation passed
genvm-lint typecheck contracts/verdict_market.py # ✓ No type errors found
genvm-lint schema contracts/verdict_market.py --output schema.json
                                                  # ✓ generates a full 32-method ABI schema
                                                  #   (23 view, 9 write) with no errors

pytest tests/direct/ -v                          # ✓ 28 passed
```

The 28 direct-mode tests (`tests/direct/test_verdict_market.py`) actually execute the contract in-process against `genlayer-test`'s "direct" runner — deploying it, mocking the web/LLM calls, warping its deterministic clock past betting/dispute/hard-expiry deadlines, and asserting on real payout arithmetic — rather than merely asserting the code parses. They cover: staking and escrow accounting, the full resolve → dispute (both overturned and rejected) → finalize → claim lifecycle with exact pro-rata payout math, the "nobody won" refund fallback, cancellation, the hard-expiry safety valve, protocol fee withdrawal, and — importantly — direct exercise of the Equivalence Principle validator itself via `direct_vm.run_validator(...)`, confirming it agrees on matching evidence and disagrees on a conflicting outcome, an out-of-tolerance confidence score, or a leader that errored.

`tests/direct/conftest.py` contains a small, platform-gated (`os.name == "nt"`) compatibility shim for a Windows-only bug in `genlayer-test` 0.29.2's temp-file cleanup (`os.unlink` on a still-open, `dup2`'d file descriptor) — harmless and inert on Linux/macOS, needed to run this suite on a Windows development machine at all.

## Project layout

```
contracts/verdict_market.py       The contract (single file, self-contained)
tests/direct/test_verdict_market.py   28 direct-mode tests (see above)
tests/direct/conftest.py          Windows test-runner compatibility shim (see above)
```

## Deploying

`VerdictMarket.__init__` takes **no constructor arguments**. Every deploy-time
setting (question, outcomes, evidence sources, resolution criteria, timing,
stake/bond amounts, fee) is a `DEFAULT_*` module constant near the top of
`contracts/verdict_market.py` instead of a constructor parameter — deploying
is a single click / single command, with no argument form to fill in first.
The deployer's own address automatically becomes `fee_recipient`.

To run a *different* market (a different question, outcomes, source URLs,
timing, or fee), edit the `DEFAULT_*` constants in the contract source and
redeploy — nothing else in the contract needs to change. Each deployed
instance is one market; to run several markets concurrently, deploy the
(edited, if needed) file multiple times.

1. **GenLayer Studio** ([studio.genlayer.com](https://studio.genlayer.com)): use **"Add From File"** in the Contracts sidebar to upload `contracts/verdict_market.py` directly, rather than copy-pasting its text in — copy-paste can silently drop or alter the required first-line version comment (`# { "Depends": ... }`), which surfaces as a generic "could not load contract schema" error. Once loaded, there are no constructor fields to fill in — just click **Deploy**.
2. **CLI**:
   ```bash
   genlayer deploy --contract contracts/verdict_market.py
   ```

Always run `genvm-lint check <file>` before deploying — see the "Two real bugs" section above for exactly the kind of failure it (and this README) will save you from.
