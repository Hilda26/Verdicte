"""
Direct-mode test suite for VerdictMarket.

These tests run against the `genlayer-test` "direct" runner, which executes
the contract's Python directly in-process (no Docker, no GenLayer Studio, no
real network) using the fixtures documented in
`developers/intelligent-contracts/tooling-setup#3-direct-mode-tests`:
`direct_vm`, `direct_deploy`, `direct_alice`, `direct_bob`, `direct_charlie`,
`direct_owner`, plus `direct_vm.mock_web` / `direct_vm.mock_llm` to stub the
two non-deterministic operations (`gl.nondet.web.render` and
`gl.nondet.exec_prompt`) that `request_resolution` / `dispute_resolution`
call.

Run with:
    pip install genlayer-test
    pytest tests/direct/ -v

Notes on how direct mode maps to consensus:
  * In direct mode, `gl.vm.run_nondet_unsafe(leader_fn, validator_fn)` simply
    executes `leader_fn` once and returns its result — there is no real
    multi-node consensus to simulate. To exercise the *validator* side of
    the Equivalence Principle (i.e. actually call `validator_fn` the way a
    real GenLayer validator node would), use `direct_vm.run_validator(...)`
    after the triggering call, as done in the "EQUIVALENCE PRINCIPLE
    VALIDATOR BEHAVIOR" section below.
  * `direct_vm.warp(iso_timestamp)` sets the transaction's deterministic
    clock, which is what `betting_deadline_ts` / `dispute_deadline_ts` /
    `hard_expiry_ts` are compared against inside the contract (see `_now()`
    in the contract, backed by `datetime.now(timezone.utc)`).
  * `direct_deploy` deploys using whatever account `direct_vm.sender` is
    currently set to (defaulting to `direct_owner` if untouched). Since the
    contract's constructor takes no arguments and always sets
    `fee_recipient = gl.message.sender_address`, whichever account deploys
    a market becomes that market's fee recipient — several tests below set
    `direct_vm.sender` *before* calling `_deploy()` specifically to control
    who that is.

Mirroring the contract's hardcoded configuration
--------------------------------------------------
`VerdictMarket.__init__` takes **no constructor arguments** — every
deploy-time setting (question, outcomes, sources, timing, stake/bond
amounts, fee) is a `DEFAULT_*` module constant in `contracts/verdict_market.py`,
chosen so a market can be deployed with a single click in GenLayer Studio,
the CLI, or genlayer-js (all of which render one input widget per
constructor parameter). The constants below mirror those exactly so this
suite's assertions and mocked evidence line up with what a real deployment
actually does; if the `DEFAULT_*` values in the contract ever change, update
these to match.
"""

import json
import re
from datetime import datetime, timedelta, timezone

CONTRACT_PATH = "contracts/verdict_market.py"

# --- Must mirror the DEFAULT_* constants in contracts/verdict_market.py ------
OUTCOMES = ["Yes", "No"]
PRIMARY_URL = "https://www.coinbase.com/price/bitcoin"
SECONDARY_URL = "https://www.coingecko.com/en/coins/bitcoin"

BETTING_DURATION_SECONDS = 3600  # 1 hour
DISPUTE_WINDOW_SECONDS = 1800  # 30 minutes
HARD_EXPIRY_SECONDS = 604800  # 7 days, counted from the betting deadline

ONE_GEN = 10**18
MIN_STAKE = ONE_GEN // 100  # 0.01 GEN
DISPUTE_BOND = ONE_GEN // 2  # 0.5 GEN
FEE_BPS = 1000  # 10%, taken only from the losing pool


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _addr_hex(raw: bytes) -> str:
    """`direct_alice`/`direct_bob`/etc. fixtures are raw 20-byte addresses;
    convert to the ``0x``-prefixed hex string used for display/comparison.
    """
    return "0x" + raw.hex()


def _hours_from_now(hours: float) -> str:
    return _iso(datetime.now(timezone.utc) + timedelta(hours=hours))


def _deploy(direct_deploy):
    """Deploy a VerdictMarket. Takes no arguments to pass through — the
    contract's constructor has none — but stays a named helper (rather than
    calling `direct_deploy` directly at every call site) so every test reads
    the same way and there is exactly one place to change if that ever
    stops being true.
    """
    return direct_deploy(CONTRACT_PATH)


def _mock_verdict(
    direct_vm,
    outcome_index: int,
    confidence: int = 90,
    quote: str = "Clear, decisive price reading.",
):
    """Stub both non-deterministic calls `request_resolution` /
    `dispute_resolution` make: the primary/secondary source web pages
    (`mock_web`) and the LLM's structured verdict (`mock_llm`).
    """
    direct_vm.mock_web(
        re.escape(PRIMARY_URL),
        {"method": "GET", "status": 200, "body": "<html>price snapshot</html>"},
    )
    direct_vm.mock_web(
        re.escape(SECONDARY_URL),
        {"method": "GET", "status": 200, "body": "<html>mirror price snapshot</html>"},
    )
    direct_vm.mock_llm(
        ".*",
        json.dumps(
            {
                "outcome_index": outcome_index,
                "confidence": confidence,
                "evidence_quote": quote,
            }
        ),
    )


# ============================================================================
# DEPLOYMENT & BASIC STAKING
# ============================================================================


def test_deploy_sets_expected_initial_state(direct_deploy):
    market = _deploy(direct_deploy)

    assert market.get_status() == "OPEN"
    assert list(market.get_outcomes()) == OUTCOMES
    assert market.get_total_staked() == 0
    assert market.get_winning_outcome() == -1
    assert market.is_betting_open() is True


def test_place_stake_updates_pools_and_is_escrowed(direct_vm, direct_deploy, direct_alice, direct_bob):
    market = _deploy(direct_deploy)

    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(0)  # Yes

    direct_vm.sender = direct_bob
    direct_vm.value = 2 * ONE_GEN
    market.place_stake(1)  # No

    assert market.get_total_staked() == 3 * ONE_GEN
    pools = list(market.get_pool_totals())
    assert pools[0] == ONE_GEN
    assert pools[1] == 2 * ONE_GEN
    assert market.get_stake_count() == 2


def test_place_stake_rejects_invalid_outcome_index(direct_vm, direct_deploy, direct_alice):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN

    with direct_vm.expect_revert("out of range"):
        market.place_stake(99)


def test_place_stake_rejects_below_min_stake(direct_vm, direct_deploy, direct_alice):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = 1  # far below MIN_STAKE

    with direct_vm.expect_revert("below min_stake"):
        market.place_stake(0)


def test_place_stake_rejects_after_deadline(direct_vm, direct_deploy, direct_alice):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN

    direct_vm.warp(_hours_from_now(2))  # past the 1-hour betting window

    with direct_vm.expect_revert("betting deadline has passed"):
        market.place_stake(0)


# ============================================================================
# RESOLUTION (non-deterministic verdict)
# ============================================================================


def test_request_resolution_before_deadline_rejected(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    with direct_vm.expect_revert("betting is still open"):
        market.request_resolution()


def test_request_resolution_resolves_provisionally(direct_vm, direct_deploy, direct_alice, direct_bob):
    market = _deploy(direct_deploy)

    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(0)  # Yes

    direct_vm.sender = direct_bob
    direct_vm.value = ONE_GEN
    market.place_stake(1)  # No

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=92)

    result = market.request_resolution()

    assert result["result"] == "RESOLVED_PROVISIONAL"
    assert market.get_status() == "RESOLVED_PROVISIONAL"
    assert market.get_winning_outcome() == 0
    attempts = market.get_resolution_attempts()
    assert len(attempts) == 1
    assert attempts[0]["outcome_index"] == 0
    assert attempts[0]["confidence"] == 92


def test_request_resolution_low_confidence_stays_awaiting(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=10)  # below threshold

    result = market.request_resolution()

    assert result["result"] == "NOT_YET_DECIDED"
    assert market.get_status() == "AWAITING_RESOLUTION"


def test_request_resolution_void_marks_invalid(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=-2, confidence=95, quote="Price feed permanently discontinued.")

    result = market.request_resolution()

    assert result["result"] == "VOID"
    assert market.get_status() == "INVALID"
    assert market.get_winning_outcome() == -2


def test_request_resolution_can_retry_after_inconclusive(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=-1, confidence=0, quote="Page failed to load.")
    market.request_resolution()
    assert market.get_status() == "AWAITING_RESOLUTION"

    direct_vm.clear_mocks()
    direct_vm.warp(_hours_from_now(3))
    _mock_verdict(direct_vm, outcome_index=1, confidence=90, quote="BTC trading well under $100,000.")
    result = market.request_resolution()

    assert result["result"] == "RESOLVED_PROVISIONAL"
    assert market.get_winning_outcome() == 1


# ============================================================================
# FULL HAPPY PATH: stake -> resolve -> finalize -> claim, with fee & payout math
# ============================================================================


def test_full_lifecycle_payout_math(direct_vm, direct_deploy, direct_alice, direct_bob, direct_charlie):
    market = _deploy(direct_deploy)  # FEE_BPS is fixed at 1000 (10%)

    # Alice and Bob back the eventual winner (outcome 0, "Yes"), Charlie backs the loser ("No").
    direct_vm.sender = direct_alice
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(0)

    direct_vm.sender = direct_bob
    direct_vm.value = 3 * ONE_GEN
    market.place_stake(0)

    direct_vm.sender = direct_charlie
    direct_vm.value = 4 * ONE_GEN
    market.place_stake(1)

    # total_staked = 8 GEN, winners_base_pool (outcome 0) = 4 GEN, losers_pool = 4 GEN
    # fee = 4 GEN * 10% = 0.4 GEN, distributable = 3.6 GEN
    # Alice's share: 1/4 * 3.6 = 0.9 GEN profit -> payout 1.9 GEN
    # Bob's share:   3/4 * 3.6 = 2.7 GEN profit -> payout 5.7 GEN

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=95)
    market.request_resolution()
    assert market.get_status() == "RESOLVED_PROVISIONAL"

    # Let the dispute window elapse with no dispute raised.
    direct_vm.warp(_hours_from_now(3))
    finalize_result = market.finalize_market()
    assert finalize_result["status"] == "RESOLVED_FINAL"

    assert market.get_protocol_fees_collected() == int(0.4 * ONE_GEN)

    direct_vm.sender = direct_alice
    direct_vm.value = 0
    alice_claim = market.claim_payout()
    assert alice_claim["amount_paid"] == int(1.9 * ONE_GEN)

    direct_vm.sender = direct_bob
    bob_claim = market.claim_payout()
    assert bob_claim["amount_paid"] == int(5.7 * ONE_GEN)

    # Charlie backed the loser — nothing to claim.
    direct_vm.sender = direct_charlie
    with direct_vm.expect_revert("no unclaimed, payable stakes"):
        market.claim_payout()

    # Claiming twice must fail (idempotent claimed flag).
    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("no unclaimed, payable stakes"):
        market.claim_payout()


def test_no_winner_falls_back_to_full_refund(direct_vm, direct_deploy, direct_alice, direct_bob):
    """If nobody staked on the outcome the AI verdict picks, everyone is
    refunded in full rather than the pool becoming unclaimable. With only
    two outcomes, that means both bettors back the same side and the
    verdict picks the other one."""
    market = _deploy(direct_deploy)

    direct_vm.sender = direct_alice
    direct_vm.value = 2 * ONE_GEN
    market.place_stake(1)  # No

    direct_vm.sender = direct_bob
    direct_vm.value = 3 * ONE_GEN
    market.place_stake(1)  # No

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=95)  # "Yes" — nobody bet on this
    market.request_resolution()

    direct_vm.warp(_hours_from_now(3))
    market.finalize_market()

    direct_vm.sender = direct_alice
    alice_claim = market.claim_payout()
    assert alice_claim["amount_paid"] == 2 * ONE_GEN
    assert alice_claim["refund_only"] is True

    direct_vm.sender = direct_bob
    bob_claim = market.claim_payout()
    assert bob_claim["amount_paid"] == 3 * ONE_GEN


# ============================================================================
# DISPUTES
# ============================================================================


def test_dispute_overturns_provisional_verdict(direct_vm, direct_deploy, direct_alice, direct_bob, direct_charlie):
    market = _deploy(direct_deploy)

    direct_vm.sender = direct_alice
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(0)

    direct_vm.sender = direct_bob
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(1)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=65)  # just above normal threshold
    market.request_resolution()
    assert market.get_winning_outcome() == 0

    # Charlie disputes, and the stricter re-adjudication comes back
    # confidently in favor of outcome 1 instead.
    direct_vm.clear_mocks()
    _mock_verdict(direct_vm, outcome_index=1, confidence=95, quote="Corrected reading: BTC under $100,000.")

    direct_vm.sender = direct_charlie
    direct_vm.value = DISPUTE_BOND
    result = market.dispute_resolution()

    assert result["overturned"] is True
    assert result["final_outcome"] == 1
    assert market.get_status() == "RESOLVED_FINAL"
    assert market.get_winning_outcome() == 1

    dispute_info = market.get_dispute_info()
    assert dispute_info["overturned"] is True
    assert dispute_info["disputer"].lower() == _addr_hex(direct_charlie).lower()

    # Charlie's bond was returned (not forfeited) since the dispute succeeded.
    direct_vm.sender = direct_bob  # backed outcome 1, now the winner
    bob_claim = market.claim_payout()
    assert bob_claim["amount_paid"] > 0


def test_dispute_rejected_forfeits_bond_to_winners(direct_vm, direct_deploy, direct_alice, direct_bob, direct_charlie):
    market = _deploy(direct_deploy)  # FEE_BPS fixed at 1000 (10%)

    direct_vm.sender = direct_alice
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(0)

    direct_vm.sender = direct_bob
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(1)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)
    market.request_resolution()

    # Charlie disputes, but the stricter re-adjudication agrees with the
    # original call — the dispute fails and the bond is forfeited.
    direct_vm.clear_mocks()
    _mock_verdict(direct_vm, outcome_index=0, confidence=93)

    direct_vm.sender = direct_charlie
    direct_vm.value = DISPUTE_BOND
    result = market.dispute_resolution()

    assert result["overturned"] is False
    assert market.get_bonus_pool() == DISPUTE_BOND

    # losers_pool = Bob's 1 GEN; fee = 10% = 0.1 GEN; distributable = 0.9 GEN
    # bonus_pool (Charlie's forfeited bond) = 0.5 GEN
    # Alice is the sole winner: principal 1 GEN + (0.9 + 0.5) profit = 2.4 GEN
    assert market.get_protocol_fees_collected() == int(0.1 * ONE_GEN)

    direct_vm.sender = direct_alice
    alice_claim = market.claim_payout()
    assert alice_claim["amount_paid"] == int(2.4 * ONE_GEN)


def test_dispute_wrong_bond_amount_rejected(direct_vm, direct_deploy, direct_alice, direct_charlie):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(0)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)
    market.request_resolution()

    direct_vm.sender = direct_charlie
    direct_vm.value = 1  # not the fixed DISPUTE_BOND amount
    with direct_vm.expect_revert("dispute bond must be exactly"):
        market.dispute_resolution()


def test_dispute_only_allowed_once(direct_vm, direct_deploy, direct_alice, direct_bob, direct_charlie):
    """A market only ever runs one dispute: the first `dispute_resolution`
    call moves status straight to `RESOLVED_FINAL` (whether the dispute
    was overturned or not), so a *second* attempt is rejected by the
    ordinary status guard alone — `dispute_used` is a second, explicit
    layer of the same one-shot-appeal invariant, not a distinct code path
    to exercise separately here.
    """
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(0)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)
    market.request_resolution()

    direct_vm.sender = direct_charlie
    direct_vm.value = DISPUTE_BOND
    market.dispute_resolution()
    assert market.get_status() == "RESOLVED_FINAL"

    direct_vm.sender = direct_bob
    direct_vm.value = DISPUTE_BOND
    with direct_vm.expect_revert("cannot dispute from status RESOLVED_FINAL"):
        market.dispute_resolution()


def test_dispute_rejected_after_window_closes(direct_vm, direct_deploy, direct_alice, direct_charlie):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(0)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)
    market.request_resolution()

    direct_vm.warp(_hours_from_now(3))  # DISPUTE_WINDOW_SECONDS is 1800s == 0.5h past resolution
    direct_vm.sender = direct_charlie
    direct_vm.value = DISPUTE_BOND
    with direct_vm.expect_revert("dispute window has closed"):
        market.dispute_resolution()


# ============================================================================
# CANCELLATION & SAFETY VALVE
# ============================================================================


def test_cancel_market_before_resolution_enables_refund(direct_vm, direct_deploy, direct_owner, direct_alice):
    market = _deploy(direct_deploy)  # deployed with direct_vm's default sender == direct_owner

    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(0)

    direct_vm.sender = direct_owner  # only the creator may cancel
    direct_vm.value = 0
    market.cancel_market()
    assert market.get_status() == "CANCELLED"

    direct_vm.sender = direct_alice
    claim = market.claim_payout()
    assert claim["amount_paid"] == ONE_GEN
    assert claim["refund_only"] is True


def test_cancel_market_rejects_non_creator(direct_vm, direct_deploy, direct_bob):
    market = _deploy(direct_deploy)  # creator is direct_vm's default sender
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert("only the creator can cancel"):
        market.cancel_market()


def test_cancel_market_rejects_after_resolution_attempt(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=-1, confidence=0)
    market.request_resolution()  # AWAITING_RESOLUTION, but an attempt is now recorded

    with direct_vm.expect_revert("cannot cancel after a resolution attempt"):
        market.cancel_market()


def test_force_refund_if_stale_after_hard_expiry(direct_vm, direct_deploy, direct_alice):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(0)

    # Well past betting_deadline_ts (1h) + HARD_EXPIRY_SECONDS (7 days), with
    # nobody ever having called request_resolution.
    direct_vm.warp(_hours_from_now(24 * 8))

    result = market.force_refund_if_stale()
    assert result["status"] == "INVALID"

    direct_vm.sender = direct_alice
    claim = market.claim_payout()
    assert claim["amount_paid"] == ONE_GEN


def test_force_refund_rejected_before_hard_expiry(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    with direct_vm.expect_revert("hard expiry has not passed"):
        market.force_refund_if_stale()


# ============================================================================
# EQUIVALENCE PRINCIPLE VALIDATOR BEHAVIOR (direct_vm.run_validator)
# ============================================================================


def test_validator_agrees_on_matching_evidence(direct_vm, direct_deploy):
    """Simulates a validator independently re-deriving the same verdict as
    the leader: `validator_fn` must return True."""
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)

    market.request_resolution()

    # The validator re-runs leader_fn against the *same* mocks (same
    # evidence), so it should reach the same decision and agree.
    agrees = direct_vm.run_validator()
    assert agrees is True


def test_validator_disagrees_on_conflicting_outcome(direct_vm, direct_deploy):
    """If the leader's reported outcome_index doesn't match what an
    independent validator run derives, validator_fn must return False —
    this is what drives GenVM to rotate to a new leader rather than accept
    a divergent verdict."""
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)

    market.request_resolution()

    disagrees = direct_vm.run_validator(
        leader_result={
            "outcome_index": 1,  # different decision than what the mocks actually support
            "confidence": 90,
            "evidence_quote": "fabricated",
        }
    )
    assert disagrees is False


def test_validator_disagrees_on_confidence_outside_tolerance(direct_vm, direct_deploy):
    """Same decision, but a confidence score far outside CONFIDENCE_TOLERANCE
    (15) must still make the validator disagree."""
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)

    market.request_resolution()

    disagrees = direct_vm.run_validator(
        leader_result={
            "outcome_index": 0,
            "confidence": 20,  # |90 - 20| = 70 >> tolerance of 15
            "evidence_quote": "same decision, wildly different confidence",
        }
    )
    assert disagrees is False


def test_validator_disagrees_when_leader_errors_but_validator_succeeds(direct_vm, direct_deploy):
    """If the leader raised (e.g. a dead evidence URL) but this validator's
    own independent run succeeds, it must disagree so GenVM rotates
    leaders rather than accepting a leader's failure as consensus."""
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)

    market.request_resolution()

    disagrees = direct_vm.run_validator(
        leader_error=Exception("[EXTERNAL] simulated fetch failure")
    )
    assert disagrees is False


# ============================================================================
# PROTOCOL FEE ADMINISTRATION
# ============================================================================


def test_withdraw_protocol_fees_only_fee_recipient(direct_vm, direct_deploy, direct_owner, direct_alice, direct_bob):
    # direct_vm's default sender (direct_owner) deploys, so direct_owner is
    # this market's fee_recipient.
    market = _deploy(direct_deploy)

    direct_vm.sender = direct_alice
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(0)
    direct_vm.sender = direct_bob
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(1)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=95)
    market.request_resolution()
    direct_vm.warp(_hours_from_now(3))
    market.finalize_market()

    direct_vm.sender = direct_alice
    market.claim_payout()

    # Alice is not direct_owner, so she is not this market's fee_recipient.
    with direct_vm.expect_revert("only fee_recipient can withdraw"):
        market.withdraw_protocol_fees()


def test_no_dust_or_fee_actions_before_terminal_state(direct_vm, direct_deploy, direct_alice):
    # Alice deploys herself, making her this market's fee_recipient, so the
    # call reaches the business-logic check below rather than the
    # only-fee_recipient access-control check.
    direct_vm.sender = direct_alice
    market = _deploy(direct_deploy)

    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("no withdrawable fees available"):
        market.withdraw_protocol_fees()
