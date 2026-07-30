# VerdictMarket

An AI-adjudicated, parimutuel prediction market **factory** for [GenLayer](https://www.genlayer.com/) — a single, self-contained Intelligent Contract (`contracts/verdict_market.py`, ~2,300 lines including full docstrings and design-rationale comments) submitted as a reusable contract primitive.

> **Note on the deployed address below:** [`0x2b6A04D59573bc17B21eCba1969CdB72F3EF84C3`](https://studio.genlayer.com) on Studionet is an earlier, **single-market** revision of this contract (a fixed constructor with 12 arguments, one market per deployment). This repository has since been redesigned into the multi-market factory described below — a genuinely different ABI (zero-argument constructor, `market_id`-scoped methods) — so that old address does not run this version. Redeploy the current `contracts/verdict_market.py` to get a fresh address for the factory design.

## What it is

VerdictMarket lets anyone deploy **one contract** that hosts **many independent prediction markets**. Each market asks a real-world, web-verifiable question ("Who won match X?", "Did event Y happen by deadline D?"), takes pari-mutuel GEN stakes on the possible outcomes, and resolves **itself** — no oracle multisig, no centralized API, no trusted reporter — by:

1. Fetching the page(s) that describe the real-world result (`gl.nondet.web.render`).
2. Asking an LLM to extract a structured verdict from that evidence (`gl.nondet.exec_prompt`).
3. Requiring GenLayer's validators to agree on the **decision** encoded in that verdict — not the raw page content or the model's prose — via a custom Equivalence Principle validator (`gl.vm.run_nondet_unsafe`).
4. Only after that consensus verdict is deterministically agreed upon, moving GEN that was held in escrow.

Deploying the contract (`__init__`, zero arguments) auto-creates one starter market (`market_id` 0) from hardcoded defaults, so a fresh deployment is immediately usable with a single click. Anyone can then call `create_market(...)` to add another, fully independent market — its own outcomes, evidence sources, timing, stakes, disputes, and payouts — to the *same* deployed contract, addressed by its own `market_id`. Nothing about one market's lifecycle ever reads, blocks, or depends on another's.

It goes well beyond the toy `PredictionMarket` example in the GenLayer docs (a single boolean football-score fetch, no staking, no escrow, no dispute path, and no ability to host more than one question at all) by adding a full pari-mutuel staking pool per market, a **bonded AI re-adjudication ("appeal") tier**, pull-based payout claiming, protocol fees, a hard-expiry refund safety valve, a contract-wide audit log, and permissionless multi-market hosting — the things a real market platform needs to actually hold other people's money safely at scale. This makes it a genuinely reusable primitive (sports/election/macro forecasting markets, "did the bounty ship" markets, "did the SLA get met" markets), not a one-off demo.

| Requirement | How it's satisfied |
|---|---|
| Non-deterministic | Web fetch + LLM call inside `_run_verdict`, isolated in nondet closures |
| Consensus verdict | `gl.vm.run_nondet_unsafe` with a bespoke validator — never `strict_eq` on LLM output |
| Escrow | All stakes held in the contract's own GEN balance from `place_stake` until a final, consensus-approved verdict authorizes payout/refund |
| Web fetch/access | Each market's entire reason to exist: reading a live web page and turning it into an on-chain fact |

## Lifecycle (per `market_id`)

```
deploy()  ← no arguments; auto-creates market_id 0 from hardcoded defaults
    │                                    create_market(...) ← anyone, anytime,
    ▼                                    makes a new independent market_id
  OPEN ─────────────────────────────────────────────────► CANCELLED
    │ place_stake(market_id, ...) while betting              (creator, pre-resolution)
    │ deadline not reached
    ▼
(betting_deadline passes)
    │
    │ request_resolution(market_id)  ← non-deterministic AI verdict #1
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
                       settle at zero)
```

A safety valve, `force_refund_if_stale(market_id)`, is available at every non-terminal stage: once that market's `hard_expiry_ts` passes with no final resolution, anyone can void it and open full refunds — GEN can never be locked forever by an unresponsive resolution source or an abandoned market.

## How consensus is used (the important part)

- **`strict_eq` is never used on anything an LLM touched.** Every AI verdict goes through `gl.vm.run_nondet_unsafe` with a purpose-built validator (`_run_verdict` → `leader_fn` / `validator_fn` in the contract). This sidesteps the single most common cause of permanently stuck ("undetermined") Intelligent Contract transactions.
- **Decision compared exactly, confidence compared with tolerance.** The validator requires the leader and each validator to agree *exactly* on which outcome the evidence supports, but allows the reported confidence scores to differ within a small band (`CONFIDENCE_TOLERANCE`). This follows the docs' guidance to "compare the decision, not the reasoning" — confidence is a noisy self-assessment even when the underlying judgment is identical.
- **Errors rotate leaders, they don't lock in garbage.** If the leader's web fetch or LLM call fails or returns unparseable output, the validator disagrees rather than accepting a broken result, which drives GenVM to rotate to a new leader (see `_normalize_verdict`, `validator_fn`).
- **Storage/nondet discipline.** Every non-deterministic closure only closes over plain values copied out of the relevant `Market` record *before* the closure is defined; no nondet closure ever touches storage, calls another contract, or emits a message. All of that happens only after `run_nondet_unsafe` returns.
- **Dispute bonds are punitive and market-funded.** A failed dispute's bond isn't burned or sent to the creator — it's added to the *winning* outcome's payout pool, becoming extra profit for the participants who staked correctly, funded by the challenger who was wrong.
- **Prompt-injection surface is minimized.** The only free-form text that ever reaches an LLM prompt is a market's own `question`/`resolution_criteria` (fixed once, at that market's `create_market` call) and the fetched page's text, always presented as clearly fenced, inert data. Bettors placing stakes only ever supply a `market_id` and an integer outcome index — they cannot inject prompt text at all.

Full design rationale (8 numbered decisions, including why payouts are pull-based rather than push-based, why the file avoids floating-point money math, and why markets live in one `DynArray[Market]` rather than flat top-level fields) is documented in the module docstring at the top of `contracts/verdict_market.py`.

## Multi-market design

- **One deployment, many markets.** `self.markets: DynArray[Market]` holds every market this contract has ever hosted; a `market_id` is simply that market's index. `create_market(...)` is permissionless — any address can call it, and becomes that specific market's `creator`/`fee_recipient`. This mirrors how a real prediction-market platform lets anyone list a new market.
- **Every per-market method takes `market_id` first.** `place_stake`, `request_resolution`, `dispute_resolution`, `finalize_market`, `claim_payout`, `cancel_market`, `force_refund_if_stale`, `withdraw_protocol_fees`, `sweep_dust`, and every market-scoped view method all take `market_id` as their first argument, resolved once via a private `_market(market_id)` helper that gives a clear, consistent error on an invalid id.
- **Contract-wide audit log.** `self.audit_log` is one append-only `DynArray[AuditLogEntry]` shared across every market, with each entry tagged by `market_id`. `get_audit_log(market_id, offset, limit)` filters to one market, or pass `-1` to see every market's history interleaved.
- **Browsing.** `get_market_count()` and `list_market_summaries(offset, limit)` let a front end discover and page through every market this contract hosts without needing to know `market_id`s in advance.
- **Per-market GEN accounting stays isolated even though the contract's on-chain balance is shared.** `sweep_dust(market_id)` computes that market's own outstanding obligation from its own `total_staked`/`protocol_fees_withdrawn`/paid-out stakes — never from the contract's raw pooled balance — so one market's still-unclaimed GEN can never be mistaken for another market's leftover dust. Covered explicitly by `test_sweep_dust_is_scoped_to_its_own_market`.

## Real issues this submission found and worked around

Rather than trust the docs' code snippets blindly, this contract was checked against the **actual pinned SDK build** (`py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6`, which resolves to SDK build `v0.3.0-rc7`) using the real, pip-installable `genvm-linter` and `genlayer-test` tools — not just static reading of the documentation. That process surfaced genuine, reproducible issues worth flagging to other builders:

1. **Overriding `__receive__` or `__handle_undefined_method__` breaks `get_schema()` on this SDK build.** The docs (`features/special-methods`) instruct you to override these two hooks with a `@gl.public.write` / `@gl.public.write.payable` decorator. But this SDK's `genlayer/py/get_schema.py` builds the deployed ABI by collecting every `@gl.public.*`-decorated method and then raises `TypeError("public method names should not start with '__'")` for any of them — and its one exemption (`__on_errored_message__`) was never extended to cover the other two. **Overriding either hook deterministically crashes schema generation on deploy** — this is a concrete, reproducible cause of GenLayer Studio's "could not load schema" error. This contract deliberately does **not** override either method; see the long comment in the "SPECIAL METHODS" section of the contract for the full trace (exact file/line references into the SDK source).
2. **`DynArray[T]()` cannot be constructed directly at runtime** — it unconditionally raises `TypeError: this class can't be instantiated by user`. *Top-level* contract storage fields of type `DynArray[T]` are already zero-initialized to an empty collection the moment the contract is allocated, before `__init__` runs, so the correct pattern there is to append straight into the field, never reassign it.
3. **`gl.storage.inmem_allocate(DynArray[T])` — the docs' own documented pattern for allocating a generic-container field on a *freshly constructed, non-top-level* dataclass instance — actually raises `TypeError: _GenericAlias.__init__() missing 1 required positional argument: 'args'`** on this SDK build, for a bare parameterized container like `DynArray[str]` (as opposed to the docs' own example, a `@dataclass`-decorated generic). This only matters once you need more than one market's worth of state per contract — i.e. exactly the situation this multi-market redesign introduces, since each new `Market` record is constructed at runtime and appended to `self.markets`. The actual, working fix: pass a **plain Python `list`** for each `DynArray[...]`-typed dataclass field directly (e.g. `Market(outcomes=list(outcomes), pool_totals=[u256(0) for _ in outcomes], stakes=[], ...)`) — the storage-aware dataclass's field descriptor accepts and correctly converts a plain sequence, with no allocation helper needed at all. See the long comment directly above the `Market(...)` construction in `_create_market`.
4. **A genuine payout-logic bug, found only by actually running the test suite**: a participant whose stakes were *all* losers could never successfully call `claim_payout` at all (every call looked identical to "nothing to claim" and reverted), which meant their stake could never be marked `claimed` — which in turn meant `sweep_dust` could never succeed for *any* market that had even one pure-losing participant, i.e. nearly every real market. Fixed by distinguishing "no unclaimed stakes exist for the caller" (still an error) from "unclaimed stakes exist but correctly settle to zero" (now a successful, zero-payout claim that marks them settled). See `claim_payout`'s `newly_settled` tracking and `test_full_lifecycle_payout_math`'s updated assertions.

All four are called out explicitly, in place, in the contract's comments, so future readers don't have to rediscover them the hard way.

## Verification performed

This contract was not just written against the docs — it was checked with the real, official GenLayer tooling:

```bash
pip install genvm-linter genlayer-test

genvm-lint check contracts/verdict_market.py     # ✓ Lint passed (3 checks); ✓ Validation passed
genvm-lint typecheck contracts/verdict_market.py # ✓ No type errors found
genvm-lint schema contracts/verdict_market.py --output schema.json
                                                  # ✓ generates a full 35-method ABI schema
                                                  #   (25 view, 10 write) with no errors,
                                                  #   Constructor (0 params)

pytest tests/direct/ -v                          # ✓ 34 passed
```

The 34 direct-mode tests (`tests/direct/test_verdict_market.py`) actually execute the contract in-process against `genlayer-test`'s "direct" runner — deploying it, mocking the web/LLM calls, warping its deterministic clock past betting/dispute/hard-expiry deadlines, and asserting on real payout arithmetic — rather than merely asserting the code parses. They cover: staking and escrow accounting, the full resolve → dispute (both overturned and rejected) → finalize → claim lifecycle with exact pro-rata payout math, the "nobody won" refund fallback, cancellation, the hard-expiry safety valve, protocol fee withdrawal and dust sweeping (including cross-market isolation), invalid `market_id` rejection, creating and independently operating a second market, and — importantly — direct exercise of the Equivalence Principle validator itself via `direct_vm.run_validator(...)`, confirming it agrees on matching evidence and disagrees on a conflicting outcome, an out-of-tolerance confidence score, or a leader that errored.

`tests/direct/conftest.py` contains a small, platform-gated (`os.name == "nt"`) compatibility shim for a Windows-only bug in `genlayer-test` 0.29.2's temp-file cleanup (`os.unlink` on a still-open, `dup2`'d file descriptor) — harmless and inert on Linux/macOS, needed to run this suite on a Windows development machine at all.

## Project layout

```
contracts/verdict_market.py       The contract (single file, self-contained)
tests/direct/test_verdict_market.py   34 direct-mode tests (see above)
tests/direct/conftest.py          Windows test-runner compatibility shim (see above)
```

## Deploying

`VerdictMarket.__init__` takes **no constructor arguments**. Deploying auto-creates a starter market (`market_id` 0) from hardcoded `DEFAULT_*` constants near the top of `contracts/verdict_market.py` — deploying is a single click / single command, with no argument form to fill in first. The deployer's own address automatically becomes that starter market's `fee_recipient`.

To host an **additional** market with different settings, call `create_market(question, outcomes, primary_source_url, secondary_source_url, resolution_criteria, betting_duration_seconds, dispute_window_seconds, hard_expiry_seconds, min_stake, dispute_bond_amount, fee_bps)` — an ordinary write-method call made *after* deployment, returning the new `market_id`. The calling account becomes that market's `creator`/`fee_recipient`.

1. **GenLayer Studio** ([studio.genlayer.com](https://studio.genlayer.com)): use **"Add From File"** in the Contracts sidebar to upload `contracts/verdict_market.py` directly, rather than copy-pasting its text in — copy-paste can silently drop or alter the required first-line version comment (`# { "Depends": ... }`), which surfaces as a generic "could not load contract schema" error. Once loaded, there are no constructor fields to fill in — just click **Deploy**.
2. **CLI**:
   ```bash
   genlayer deploy --contract contracts/verdict_market.py
   ```

Always run `genvm-lint check <file>` before deploying — see the "Real issues" section above for exactly the kind of failure it (and this README) will save you from.
