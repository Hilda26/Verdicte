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
    currently set to (defaulting to `direct_owner` if untouched). Since
    `__init__` always sets the auto-created starter market's
    `fee_recipient = gl.message.sender_address`, whichever account deploys
    becomes market_id 0's fee recipient — several tests below set
    `direct_vm.sender` *before* calling `_deploy()` specifically to control
    who that is. The same rule applies to `create_market`: whichever
    account calls it becomes *that* new market's creator/fee_recipient.

Multi-market factory
------------------------
`VerdictMarket` hosts many independent markets in one deployed contract.
`__init__` takes no arguments and auto-creates one starter market at
`market_id` 0 from the `DEFAULT_*` module constants (mirrored below as
`OUTCOMES` / `PRIMARY_URL` / etc., so this suite's assertions and mocked
evidence line up with what a real deployment actually does). Every
per-market method — staking, resolution, disputes, claims, cancellation,
fee administration — takes a `market_id` as its first argument. `M0` below
names the auto-created starter market; several tests further down create
additional markets via `create_market(...)` and use `M1`, `M2`, etc., to
demonstrate — and assert — that markets are fully independent of one
another.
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

# The auto-created starter market's id. Named (rather than a bare `0`
# literal at every call site) so a call like `market.place_stake(M0, 0)`
# reads unambiguously as "market_id, outcome_index" rather than two
# unexplained zeros.
M0 = 0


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
    stops being true. Auto-creates the starter market at `M0`.
    """
    return direct_deploy(CONTRACT_PATH)


def _mock_verdict(
    direct_vm,
    outcome_index: int,
    confidence: int = 90,
    quote: str = "Clear, decisive price reading.",
    primary_url: str = PRIMARY_URL,
    secondary_url: str = SECONDARY_URL,
):
    """Stub both non-deterministic calls `request_resolution` /
    `dispute_resolution` make: the primary/secondary source web pages
    (`mock_web`) and the LLM's structured verdict (`mock_llm`).
    """
    direct_vm.mock_web(
        re.escape(primary_url),
        {"method": "GET", "status": 200, "body": "<html>price snapshot</html>"},
    )
    if secondary_url:
        direct_vm.mock_web(
            re.escape(secondary_url),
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

    assert market.get_market_count() == 1
    assert market.get_status(M0) == "OPEN"
    assert list(market.get_outcomes(M0)) == OUTCOMES
    assert market.get_total_staked(M0) == 0
    assert market.get_winning_outcome(M0) == -1
    assert market.is_betting_open(M0) is True


def test_invalid_market_id_rejected(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    with direct_vm.expect_revert("invalid market_id"):
        market.get_status(1)


def test_place_stake_updates_pools_and_is_escrowed(direct_vm, direct_deploy, direct_alice, direct_bob):
    market = _deploy(direct_deploy)

    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(M0, 0)  # Yes

    direct_vm.sender = direct_bob
    direct_vm.value = 2 * ONE_GEN
    market.place_stake(M0, 1)  # No

    assert market.get_total_staked(M0) == 3 * ONE_GEN
    pools = list(market.get_pool_totals(M0))
    assert pools[0] == ONE_GEN
    assert pools[1] == 2 * ONE_GEN
    assert market.get_stake_count(M0) == 2


def test_place_stake_rejects_invalid_outcome_index(direct_vm, direct_deploy, direct_alice):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN

    with direct_vm.expect_revert("out of range"):
        market.place_stake(M0, 99)


def test_place_stake_rejects_below_min_stake(direct_vm, direct_deploy, direct_alice):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = 1  # far below MIN_STAKE

    with direct_vm.expect_revert("below min_stake"):
        market.place_stake(M0, 0)


def test_place_stake_rejects_after_deadline(direct_vm, direct_deploy, direct_alice):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN

    direct_vm.warp(_hours_from_now(2))  # past the 1-hour betting window

    with direct_vm.expect_revert("betting deadline has passed"):
        market.place_stake(M0, 0)


# ============================================================================
# MULTI-MARKET FACTORY
# ============================================================================


def test_create_market_adds_independent_second_market(direct_vm, direct_deploy, direct_alice, direct_bob):
    """Creating a second market must not disturb the first, and the two
    must accept stakes, resolve, and pay out completely independently of
    one another."""
    market = _deploy(direct_deploy)
    assert market.get_market_count() == 1

    direct_vm.sender = direct_bob
    m1 = market.create_market(
        "Did it rain in London yesterday?",
        ["Yes", "No", "Unclear"],
        "https://example.com/london-weather",
        "",
        "If the article reports measurable rainfall in London for the "
        "date in question, the outcome is 'Yes'. If it reports a dry "
        "day, the outcome is 'No'. If the report is ambiguous or "
        "missing, the outcome is 'Unclear'.",
        3600,
        900,
        86400,
        MIN_STAKE,
        DISPUTE_BOND,
        250,
    )
    assert m1 == 1
    assert market.get_market_count() == 2

    # market_id 0 (the auto-created BTC market) is untouched.
    assert market.get_status(M0) == "OPEN"
    assert list(market.get_outcomes(M0)) == OUTCOMES

    # market_id 1 (Bob's weather market) has its own, different shape.
    assert market.get_status(m1) == "OPEN"
    assert list(market.get_outcomes(m1)) == ["Yes", "No", "Unclear"]
    config = market.get_config(m1)
    assert config["fee_bps"] == 250
    assert config["creator"].lower() == _addr_hex(direct_bob).lower()

    # Staking on one market must not move the other's pools at all.
    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(M0, 0)
    direct_vm.value = 5 * ONE_GEN
    market.place_stake(m1, 1)

    assert market.get_total_staked(M0) == ONE_GEN
    assert market.get_total_staked(m1) == 5 * ONE_GEN
    assert list(market.get_pool_totals(M0)) == [ONE_GEN, 0]
    assert list(market.get_pool_totals(m1)) == [0, 5 * ONE_GEN, 0]


def test_create_market_validates_arguments(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    with direct_vm.expect_revert("outcomes must have between"):
        market.create_market(
            "Single-outcome market?",
            ["OnlyOne"],
            "https://example.com/x",
            "",
            "criteria",
            3600,
            900,
            86400,
            MIN_STAKE,
            DISPUTE_BOND,
            100,
        )


def test_list_market_summaries_and_market_scoped_audit_log(direct_vm, direct_deploy, direct_bob):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_bob
    m1 = market.create_market(
        "Second market?",
        ["A", "B"],
        "https://example.com/second",
        "",
        "criteria",
        3600,
        900,
        86400,
        MIN_STAKE,
        DISPUTE_BOND,
        100,
    )

    summaries = market.list_market_summaries(0, 10)
    assert len(summaries) == 2
    assert summaries[0]["market_id"] == M0
    assert summaries[1]["market_id"] == m1
    assert summaries[1]["question"] == "Second market?"

    # The contract-wide audit log carries entries for both markets...
    all_entries = market.get_audit_log(-1, 0, 50)
    kinds_by_market = {}
    for e in all_entries:
        kinds_by_market.setdefault(e["market_id"], []).append(e["kind"])
    assert "MARKET_CREATED" in kinds_by_market[M0]
    assert "MARKET_CREATED" in kinds_by_market[m1]

    # ...and filtering by market_id returns only that market's entries.
    m1_entries = market.get_audit_log(m1, 0, 50)
    assert all(e["market_id"] == m1 for e in m1_entries)
    assert len(m1_entries) == 1
    assert m1_entries[0]["kind"] == "MARKET_CREATED"


# ============================================================================
# RESOLUTION (non-deterministic verdict)
# ============================================================================


def test_request_resolution_before_deadline_rejected(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    with direct_vm.expect_revert("betting is still open"):
        market.request_resolution(M0)


def test_request_resolution_resolves_provisionally(direct_vm, direct_deploy, direct_alice, direct_bob):
    market = _deploy(direct_deploy)

    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(M0, 0)  # Yes

    direct_vm.sender = direct_bob
    direct_vm.value = ONE_GEN
    market.place_stake(M0, 1)  # No

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=92)

    result = market.request_resolution(M0)

    assert result["result"] == "RESOLVED_PROVISIONAL"
    assert market.get_status(M0) == "RESOLVED_PROVISIONAL"
    assert market.get_winning_outcome(M0) == 0
    attempts = market.get_resolution_attempts(M0)
    assert len(attempts) == 1
    assert attempts[0]["outcome_index"] == 0
    assert attempts[0]["confidence"] == 92


def test_request_resolution_low_confidence_stays_awaiting(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=10)  # below threshold

    result = market.request_resolution(M0)

    assert result["result"] == "NOT_YET_DECIDED"
    assert market.get_status(M0) == "AWAITING_RESOLUTION"


def test_request_resolution_void_marks_invalid(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=-2, confidence=95, quote="Price feed permanently discontinued.")

    result = market.request_resolution(M0)

    assert result["result"] == "VOID"
    assert market.get_status(M0) == "INVALID"
    assert market.get_winning_outcome(M0) == -2


def test_request_resolution_can_retry_after_inconclusive(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=-1, confidence=0, quote="Page failed to load.")
    market.request_resolution(M0)
    assert market.get_status(M0) == "AWAITING_RESOLUTION"

    direct_vm.clear_mocks()
    direct_vm.warp(_hours_from_now(3))
    _mock_verdict(direct_vm, outcome_index=1, confidence=90, quote="BTC trading well under $100,000.")
    result = market.request_resolution(M0)

    assert result["result"] == "RESOLVED_PROVISIONAL"
    assert market.get_winning_outcome(M0) == 1


# ============================================================================
# FULL HAPPY PATH: stake -> resolve -> finalize -> claim, with fee & payout math
# ============================================================================


def test_full_lifecycle_payout_math(direct_vm, direct_deploy, direct_alice, direct_bob, direct_charlie):
    market = _deploy(direct_deploy)  # FEE_BPS is fixed at 1000 (10%)

    # Alice and Bob back the eventual winner (outcome 0, "Yes"), Charlie backs the loser ("No").
    direct_vm.sender = direct_alice
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(M0, 0)

    direct_vm.sender = direct_bob
    direct_vm.value = 3 * ONE_GEN
    market.place_stake(M0, 0)

    direct_vm.sender = direct_charlie
    direct_vm.value = 4 * ONE_GEN
    market.place_stake(M0, 1)

    # total_staked = 8 GEN, winners_base_pool (outcome 0) = 4 GEN, losers_pool = 4 GEN
    # fee = 4 GEN * 10% = 0.4 GEN, distributable = 3.6 GEN
    # Alice's share: 1/4 * 3.6 = 0.9 GEN profit -> payout 1.9 GEN
    # Bob's share:   3/4 * 3.6 = 2.7 GEN profit -> payout 5.7 GEN

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=95)
    market.request_resolution(M0)
    assert market.get_status(M0) == "RESOLVED_PROVISIONAL"

    # Let the dispute window elapse with no dispute raised.
    direct_vm.warp(_hours_from_now(3))
    finalize_result = market.finalize_market(M0)
    assert finalize_result["status"] == "RESOLVED_FINAL"

    assert market.get_protocol_fees_collected(M0) == int(0.4 * ONE_GEN)

    direct_vm.sender = direct_alice
    direct_vm.value = 0
    alice_claim = market.claim_payout(M0)
    assert alice_claim["amount_paid"] == int(1.9 * ONE_GEN)

    direct_vm.sender = direct_bob
    bob_claim = market.claim_payout(M0)
    assert bob_claim["amount_paid"] == int(5.7 * ONE_GEN)

    # Charlie backed the loser — the call still succeeds (it settles his
    # stake as claimed, closing out his position) but pays nothing: his
    # principal was already redistributed to Alice and Bob above.
    direct_vm.sender = direct_charlie
    charlie_claim = market.claim_payout(M0)
    assert charlie_claim["amount_paid"] == 0
    assert charlie_claim["stakes_claimed"] == 0

    # A second call for Charlie now finds nothing left to settle at all.
    with direct_vm.expect_revert("no unclaimed stakes found"):
        market.claim_payout(M0)

    # Claiming twice must fail (idempotent claimed flag).
    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("no unclaimed stakes found"):
        market.claim_payout(M0)


def test_no_winner_falls_back_to_full_refund(direct_vm, direct_deploy, direct_alice, direct_bob):
    """If nobody staked on the outcome the AI verdict picks, everyone is
    refunded in full rather than the pool becoming unclaimable. With only
    two outcomes, that means both bettors back the same side and the
    verdict picks the other one."""
    market = _deploy(direct_deploy)

    direct_vm.sender = direct_alice
    direct_vm.value = 2 * ONE_GEN
    market.place_stake(M0, 1)  # No

    direct_vm.sender = direct_bob
    direct_vm.value = 3 * ONE_GEN
    market.place_stake(M0, 1)  # No

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=95)  # "Yes" — nobody bet on this
    market.request_resolution(M0)

    direct_vm.warp(_hours_from_now(3))
    market.finalize_market(M0)

    direct_vm.sender = direct_alice
    alice_claim = market.claim_payout(M0)
    assert alice_claim["amount_paid"] == 2 * ONE_GEN
    assert alice_claim["refund_only"] is True

    direct_vm.sender = direct_bob
    bob_claim = market.claim_payout(M0)
    assert bob_claim["amount_paid"] == 3 * ONE_GEN


# ============================================================================
# DISPUTES
# ============================================================================


def test_dispute_overturns_provisional_verdict(direct_vm, direct_deploy, direct_alice, direct_bob, direct_charlie):
    market = _deploy(direct_deploy)

    direct_vm.sender = direct_alice
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(M0, 0)

    direct_vm.sender = direct_bob
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(M0, 1)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=65)  # just above normal threshold
    market.request_resolution(M0)
    assert market.get_winning_outcome(M0) == 0

    # Charlie disputes, and the stricter re-adjudication comes back
    # confidently in favor of outcome 1 instead.
    direct_vm.clear_mocks()
    _mock_verdict(direct_vm, outcome_index=1, confidence=95, quote="Corrected reading: BTC under $100,000.")

    direct_vm.sender = direct_charlie
    direct_vm.value = DISPUTE_BOND
    result = market.dispute_resolution(M0)

    assert result["overturned"] is True
    assert result["final_outcome"] == 1
    assert market.get_status(M0) == "RESOLVED_FINAL"
    assert market.get_winning_outcome(M0) == 1

    dispute_info = market.get_dispute_info(M0)
    assert dispute_info["overturned"] is True
    assert dispute_info["disputer"].lower() == _addr_hex(direct_charlie).lower()

    # Charlie's bond was returned (not forfeited) since the dispute succeeded.
    direct_vm.sender = direct_bob  # backed outcome 1, now the winner
    bob_claim = market.claim_payout(M0)
    assert bob_claim["amount_paid"] > 0


def test_dispute_rejected_forfeits_bond_to_winners(direct_vm, direct_deploy, direct_alice, direct_bob, direct_charlie):
    market = _deploy(direct_deploy)  # FEE_BPS fixed at 1000 (10%)

    direct_vm.sender = direct_alice
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(M0, 0)

    direct_vm.sender = direct_bob
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(M0, 1)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)
    market.request_resolution(M0)

    # Charlie disputes, but the stricter re-adjudication agrees with the
    # original call — the dispute fails and the bond is forfeited.
    direct_vm.clear_mocks()
    _mock_verdict(direct_vm, outcome_index=0, confidence=93)

    direct_vm.sender = direct_charlie
    direct_vm.value = DISPUTE_BOND
    result = market.dispute_resolution(M0)

    assert result["overturned"] is False
    assert market.get_bonus_pool(M0) == DISPUTE_BOND

    # losers_pool = Bob's 1 GEN; fee = 10% = 0.1 GEN; distributable = 0.9 GEN
    # bonus_pool (Charlie's forfeited bond) = 0.5 GEN
    # Alice is the sole winner: principal 1 GEN + (0.9 + 0.5) profit = 2.4 GEN
    assert market.get_protocol_fees_collected(M0) == int(0.1 * ONE_GEN)

    direct_vm.sender = direct_alice
    alice_claim = market.claim_payout(M0)
    assert alice_claim["amount_paid"] == int(2.4 * ONE_GEN)


def test_dispute_wrong_bond_amount_rejected(direct_vm, direct_deploy, direct_alice, direct_charlie):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(M0, 0)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)
    market.request_resolution(M0)

    direct_vm.sender = direct_charlie
    direct_vm.value = 1  # not the fixed DISPUTE_BOND amount
    with direct_vm.expect_revert("dispute bond must be exactly"):
        market.dispute_resolution(M0)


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
    market.place_stake(M0, 0)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)
    market.request_resolution(M0)

    direct_vm.sender = direct_charlie
    direct_vm.value = DISPUTE_BOND
    market.dispute_resolution(M0)
    assert market.get_status(M0) == "RESOLVED_FINAL"

    direct_vm.sender = direct_bob
    direct_vm.value = DISPUTE_BOND
    with direct_vm.expect_revert("cannot dispute from status RESOLVED_FINAL"):
        market.dispute_resolution(M0)


def test_dispute_rejected_after_window_closes(direct_vm, direct_deploy, direct_alice, direct_charlie):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(M0, 0)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)
    market.request_resolution(M0)

    direct_vm.warp(_hours_from_now(3))  # DISPUTE_WINDOW_SECONDS is 1800s == 0.5h past resolution
    direct_vm.sender = direct_charlie
    direct_vm.value = DISPUTE_BOND
    with direct_vm.expect_revert("dispute window has closed"):
        market.dispute_resolution(M0)


# ============================================================================
# CANCELLATION & SAFETY VALVE
# ============================================================================


def test_cancel_market_before_resolution_enables_refund(direct_vm, direct_deploy, direct_owner, direct_alice):
    market = _deploy(direct_deploy)  # deployed with direct_vm's default sender == direct_owner

    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(M0, 0)

    direct_vm.sender = direct_owner  # only the creator may cancel
    direct_vm.value = 0
    market.cancel_market(M0)
    assert market.get_status(M0) == "CANCELLED"

    direct_vm.sender = direct_alice
    claim = market.claim_payout(M0)
    assert claim["amount_paid"] == ONE_GEN
    assert claim["refund_only"] is True


def test_cancel_market_rejects_non_creator(direct_vm, direct_deploy, direct_bob):
    market = _deploy(direct_deploy)  # creator is direct_vm's default sender
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert("only the creator can cancel"):
        market.cancel_market(M0)


def test_cancel_market_rejects_after_resolution_attempt(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=-1, confidence=0)
    market.request_resolution(M0)  # AWAITING_RESOLUTION, but an attempt is now recorded

    with direct_vm.expect_revert("cannot cancel after a resolution attempt"):
        market.cancel_market(M0)


def test_force_refund_if_stale_after_hard_expiry(direct_vm, direct_deploy, direct_alice):
    market = _deploy(direct_deploy)
    direct_vm.sender = direct_alice
    direct_vm.value = ONE_GEN
    market.place_stake(M0, 0)

    # Well past betting_deadline_ts (1h) + HARD_EXPIRY_SECONDS (7 days), with
    # nobody ever having called request_resolution.
    direct_vm.warp(_hours_from_now(24 * 8))

    result = market.force_refund_if_stale(M0)
    assert result["status"] == "INVALID"

    direct_vm.sender = direct_alice
    claim = market.claim_payout(M0)
    assert claim["amount_paid"] == ONE_GEN


def test_force_refund_rejected_before_hard_expiry(direct_vm, direct_deploy):
    market = _deploy(direct_deploy)
    with direct_vm.expect_revert("hard expiry has not passed"):
        market.force_refund_if_stale(M0)


# ============================================================================
# EQUIVALENCE PRINCIPLE VALIDATOR BEHAVIOR (direct_vm.run_validator)
# ============================================================================


def test_validator_agrees_on_matching_evidence(direct_vm, direct_deploy):
    """Simulates a validator independently re-deriving the same verdict as
    the leader: `validator_fn` must return True."""
    market = _deploy(direct_deploy)
    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=90)

    market.request_resolution(M0)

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

    market.request_resolution(M0)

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

    market.request_resolution(M0)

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

    market.request_resolution(M0)

    disagrees = direct_vm.run_validator(
        leader_error=Exception("[EXTERNAL] simulated fetch failure")
    )
    assert disagrees is False


# ============================================================================
# PROTOCOL FEE ADMINISTRATION
# ============================================================================


def test_withdraw_protocol_fees_only_fee_recipient(direct_vm, direct_deploy, direct_owner, direct_alice, direct_bob):
    # direct_vm's default sender (direct_owner) deploys, so direct_owner is
    # market_id 0's fee_recipient.
    market = _deploy(direct_deploy)

    direct_vm.sender = direct_alice
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(M0, 0)
    direct_vm.sender = direct_bob
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(M0, 1)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=95)
    market.request_resolution(M0)
    direct_vm.warp(_hours_from_now(3))
    market.finalize_market(M0)

    direct_vm.sender = direct_alice
    market.claim_payout(M0)

    # Alice is not direct_owner, so she is not this market's fee_recipient.
    with direct_vm.expect_revert("only fee_recipient can withdraw"):
        market.withdraw_protocol_fees(M0)


def test_no_dust_or_fee_actions_before_terminal_state(direct_vm, direct_deploy, direct_alice):
    # Alice deploys herself, making her market_id 0's fee_recipient, so the
    # call reaches the business-logic check below rather than the
    # only-fee_recipient access-control check.
    direct_vm.sender = direct_alice
    market = _deploy(direct_deploy)

    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("no withdrawable fees available"):
        market.withdraw_protocol_fees(M0)


def test_sweep_dust_is_scoped_to_its_own_market(direct_vm, direct_deploy, direct_owner, direct_alice, direct_bob, direct_charlie):
    """A second market's unclaimed GEN must never be sweepable as `M0`'s
    dust, even though both markets' GEN sits in the same contract-wide
    balance. If `sweep_dust`'s residual math ever regressed to using raw
    `self.balance` instead of per-market accounting, this would
    incorrectly let `M0`'s fee_recipient sweep Bob's still-live stake out
    of `m1` — this test proves it can't.
    """
    market = _deploy(direct_deploy)  # market_id 0, fee_recipient = direct_owner

    direct_vm.sender = direct_bob
    m1 = market.create_market(
        "Second, still-open market",
        ["A", "B"],
        "https://example.com/second",
        "",
        "criteria",
        3600,
        900,
        86400,
        MIN_STAKE,
        DISPUTE_BOND,
        100,
    )
    # Bob stakes into his own second market; it stays OPEN and unresolved,
    # holding 10 GEN in the *same* contract-wide balance M0 also draws from.
    direct_vm.value = 10 * ONE_GEN
    market.place_stake(m1, 0)

    # Resolve and finalize only market_id 0.
    direct_vm.sender = direct_alice
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(M0, 0)
    direct_vm.sender = direct_charlie
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(M0, 1)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=95)
    market.request_resolution(M0)
    direct_vm.warp(_hours_from_now(3))
    market.finalize_market(M0)

    direct_vm.sender = direct_alice
    market.claim_payout(M0)
    direct_vm.sender = direct_charlie  # the loser: settles his stake, pays nothing
    market.claim_payout(M0)

    # market_id 0 is fully claimed and terminal, with its 0.1 GEN fee still
    # withdrawable (not yet swept-as-dust territory) — sweep_dust(M0) must
    # correctly see "no dust" for M0 specifically, not "10.1 GEN available"
    # by mistakenly drawing on Bob's still-live m1 balance.
    direct_vm.sender = direct_owner
    with direct_vm.expect_revert("no dust available to sweep"):
        market.sweep_dust(M0)

    # Bob's stake in m1 is completely undisturbed by any of the above.
    assert market.get_total_staked(m1) == 10 * ONE_GEN
    assert market.get_status(m1) == "OPEN"


def test_sweep_dust_only_fee_recipient_and_only_when_terminal(direct_vm, direct_deploy, direct_owner, direct_alice, direct_charlie):
    market = _deploy(direct_deploy)  # direct_owner is M0's fee_recipient

    direct_vm.sender = direct_alice
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(M0, 0)
    direct_vm.sender = direct_charlie
    direct_vm.value = 1 * ONE_GEN
    market.place_stake(M0, 1)

    direct_vm.sender = direct_owner
    with direct_vm.expect_revert("market is not in a terminal state"):
        market.sweep_dust(M0)

    direct_vm.warp(_hours_from_now(2))
    _mock_verdict(direct_vm, outcome_index=0, confidence=95)
    market.request_resolution(M0)
    direct_vm.warp(_hours_from_now(3))
    market.finalize_market(M0)

    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("only fee_recipient can sweep dust"):
        market.sweep_dust(M0)

    direct_vm.sender = direct_owner
    with direct_vm.expect_revert("cannot sweep dust while stakes remain unclaimed"):
        market.sweep_dust(M0)

    direct_vm.sender = direct_alice
    market.claim_payout(M0)
    direct_vm.sender = direct_charlie  # the loser: settles his stake, pays nothing
    market.claim_payout(M0)

    # Fee (0.1 GEN) is still withdrawable, so no *dust* is left yet beyond it.
    direct_vm.sender = direct_owner
    with direct_vm.expect_revert("no dust available to sweep"):
        market.sweep_dust(M0)
