# ==========================================
# MongoDB Database Handler
# ==========================================
# Share-based (NAV) accounting for fair multi-user pools.
# NAV per share = totalPoolValue / totalShares
# On deposit: sharesIssued = depositAmount / currentNAV
# User value = userShares x currentNAV
# ==========================================

import os
import json
import calendar
import time
import urllib.request
from datetime import datetime, timedelta
from typing import Optional, Dict, List, Tuple
from pymongo import MongoClient, UpdateOne
from pymongo.errors import DuplicateKeyError
import base58
from nacl.signing import VerifyKey
from nacl.exceptions import BadSignatureError

# MongoDB connection
MONGODB_URI = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
DB_NAME = os.getenv("DB_NAME", "flub")

# Admin wallet addresses (set via env var, comma-separated)
ADMIN_WALLETS = [w.strip() for w in os.getenv("ADMIN_WALLETS", "AEWvE2xXaHSGdGCaCArb2PWdKS7K9RwoCRV7CT2CJTWq").split(",") if w.strip()]

# On-chain deposit address and token mint — mirrors src/constants/addresses.ts
# and api/rpc.ts's endpoint selection (Helius if configured, else public RPC).
POOL_WALLET = os.getenv("POOL_WALLET", "2DfxgAZ655zkgt16r53e6qZ9Cf2Rse7iCGnypDk3nFhD")
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
# BUDJU token mint — mirrors src/constants/addresses.ts TOKEN_ADDRESS. Used
# to server-side-verify the "10M BUDJU" gate for the non-custodial trading
# feature; the client-side check in WalletConnect/Balance.tsx is UI-only and
# must not be the only thing standing between a wallet and saving exchange keys.
BUDJU_MINT = os.getenv("BUDJU_MINT", "2ajYe8eh8btUZRpaZ1v7ewWDkcYJmVGvPuDTU5xrpump")
BUDJU_GATE_REQUIRED = 10_000_000
_HELIUS_API_KEY = os.getenv("HELIUS_API_KEY", "")
_SOLANA_RPC_PRIMARY = (
    f"https://mainnet.helius-rpc.com/?api-key={_HELIUS_API_KEY}" if _HELIUS_API_KEY
    else "https://api.mainnet-beta.solana.com"
)
_SOLANA_RPC_FALLBACK = "https://api.mainnet-beta.solana.com"

client = MongoClient(MONGODB_URI)
db = client[DB_NAME]

# Collections
users_collection = db["users"]
trades_collection = db["trades"]
deposits_collection = db["deposits"]
withdrawals_collection = db["withdrawals"]
trader_state_collection = db["trader_state"]
pool_state_collection = db["pool_state"]
user_preferences_collection = db["user_preferences"]
desk_notes_collection = db["desk_notes"]
desk_briefs_collection = db["desk_briefs"]
# Non-custodial trading (Oct 2026 pivot): each user's own, encrypted Swyftx
# API key. Deliberately a separate collection from `users` — this holds a
# secret, so it gets its own narrow set of accessors instead of riding along
# on every other users_collection read.
user_exchange_keys_collection = db["user_exchange_keys"]
# Per-user auto-trade tier settings/targets/cooldowns — mirrors
# trader_state_collection's shape but keyed by walletAddress instead of a
# single "admin_state" doc, so each connected user gets an independent bot.
user_trader_state_collection = db["user_trader_state"]
# Per-user trade log (Phase 2 execution). This is BUDJU's own ledger of what
# IT bought/sold for that wallet — the bot only ever trusts this, never the
# account's raw balance, so it can never touch coins the user holds that it
# didn't buy itself. Also backs each user's own Activity view.
user_trades_collection = db["user_trades"]
# code -> CoinGecko id, resolved once for any coin a connected wallet holds
# that isn't in the static ASSET_CG_IDS registry, then cached here forever
# (including a cached "not found" as cgId: None) so BUDJU never re-runs the
# full CoinGecko coin-list lookup for the same coin twice. This is what lets
# the bot price and trade literally any coin a user holds, not just the
# ~30 originally hand-picked ones.
dynamic_coin_registry_collection = db["dynamic_coin_registry"]
# How long a "CoinGecko id not found" resolution is trusted before
# resolve_coingecko_id() retries it. See that function's docstring —
# caching a negative result forever let one transient CoinGecko failure
# silently and permanently block a coin from ever being priced/traded.
NEGATIVE_CACHE_HOURS = 6
# Lifetime deposit/withdrawal ledger for the non-custodial model (Oct 2026).
# Deliberately separate from deposits_collection/withdrawals_collection —
# those mint/burn shares against the legacy shared-pool NAV, which no
# longer exists for a non-custodial wallet. This collection is just a plain
# dollar ledger per wallet: BUDJU never sees a user's real Swyftx deposit
# history, so an admin records it (in USD) from what that wallet's owner
# reports from their own Swyftx transaction history. Net P&L for a wallet is
# then: liveValue + totalWithdrawn - totalDeposited — same shape as the old
# share-based P&L, just against a live Swyftx balance instead of shares×NAV.
wallet_cash_flows_collection = db["wallet_cash_flows"]
# ── Signals / Copy Trading (Phase 1 — paper trading only, no real funds) ──
# Tracked Solana wallets (seeded from a public Dune dashboard + auto-filtered
# for wash-trading/bot behaviour), the raw swap events ingested for them via
# a Helius webhook, and the paper positions BUDJU simulates off those swaps.
# Entirely separate from every Swyftx/spot/perp collection above — this
# never touches real funds or a user's own exchange key.
copytrade_wallets_collection = db["copytrade_wallets"]
# Raw per-swap events, kept only for a bounded window (see TTL index below)
# so this can't repeat the "wrote every-minute candles until the free Mongo
# tier filled up" mistake perp_price_history already made once. Long-term
# per-wallet performance lives in copytrade_wallets' running stats instead,
# which is tiny and never pruned.
copytrade_events_collection = db["copytrade_events"]
copytrade_positions_collection = db["copytrade_positions"]
# Small singleton-style state docs (_id is a fixed string per concern) —
# e.g. the Helius webhook ID/address-list hash, last Dune refresh time.
copytrade_state_collection = db["copytrade_state"]

# Create indexes (create_index is idempotent — safe to run on every cold start)
users_collection.create_index("walletAddress", unique=True)
trades_collection.create_index([("timestamp", -1)])
deposits_collection.create_index([("userId", 1), ("timestamp", -1)])
deposits_collection.create_index("txHash", unique=True)
trades_collection.create_index("swyftxId", unique=True, sparse=True)
withdrawals_collection.create_index([("userId", 1), ("timestamp", -1)])
trades_collection.create_index([("coin", 1), ("timestamp", -1)])
users_collection.create_index([("isActive", 1), ("shares", -1)])
user_preferences_collection.create_index("walletAddress", unique=True)
desk_notes_collection.create_index([("createdAt", -1)])
desk_briefs_collection.create_index([("createdAt", -1)])
user_exchange_keys_collection.create_index("walletAddress", unique=True)
user_trader_state_collection.create_index("walletAddress", unique=True)
user_trades_collection.create_index([("walletAddress", 1), ("timestamp", -1)])
dynamic_coin_registry_collection.create_index("code", unique=True)
wallet_cash_flows_collection.create_index([("walletAddress", 1), ("timestamp", 1)])
copytrade_wallets_collection.create_index("address", unique=True)
copytrade_wallets_collection.create_index([("status", 1), ("stats.totalPnlUsd", -1)])
copytrade_events_collection.create_index("signature", unique=True)
copytrade_events_collection.create_index([("walletAddress", 1), ("blockTime", -1)])
# TTL index — raw swap events auto-expire 90 days after ingestion. This is
# the deliberate fix for the MongoDB-fills-up lesson: unlike perp candles,
# nothing here needs to survive past the retention window, because every
# number that matters long-term (wins/losses/P&L per wallet) is already
# rolled up onto copytrade_wallets_collection at close time.
copytrade_events_collection.create_index("createdAt", expireAfterSeconds=90 * 24 * 60 * 60)
copytrade_positions_collection.create_index([("walletAddress", 1), ("status", 1)])
copytrade_positions_collection.create_index([("status", 1), ("entryAt", -1)])
copytrade_positions_collection.create_index([("walletAddress", 1), ("tokenMint", 1), ("status", 1)])


def verify_wallet_signature(wallet_address: str, message: str, signature: List[int]) -> bool:
    try:
        public_key_bytes = base58.b58decode(wallet_address)
        verify_key = VerifyKey(public_key_bytes)
        signature_bytes = bytes(signature)
        message_bytes = message.encode('utf-8')
        verify_key.verify(message_bytes, signature_bytes)
        return True
    except (BadSignatureError, Exception) as e:
        print(f"Signature verification failed: {e}")
        return False


def register_user(wallet_address: str, signature: List[int] = None, message: str = None) -> Dict:
    if signature and message:
        if not verify_wallet_signature(wallet_address, message, signature):
            raise ValueError("Invalid signature")

    existing_user = users_collection.find_one({"walletAddress": wallet_address})
    if existing_user:
        users_collection.update_one(
            {"walletAddress": wallet_address},
            {"$set": {"lastLogin": datetime.utcnow()}}
        )
        return format_user_data(existing_user)

    new_user = {
        "walletAddress": wallet_address,
        "shares": 0.0,
        "allocation": 0.0,
        "totalDeposited": 0.0,
        "totalWithdrawn": 0.0,
        "holdings": {},
        "joinedDate": datetime.utcnow(),
        "lastLogin": datetime.utcnow(),
        "isActive": True
    }

    try:
        users_collection.insert_one(new_user)
        return format_user_data(new_user)
    except DuplicateKeyError:
        existing_user = users_collection.find_one({"walletAddress": wallet_address})
        return format_user_data(existing_user)


def is_admin(wallet_address: str) -> bool:
    return wallet_address in ADMIN_WALLETS


def format_user_data(user: Dict) -> Dict:
    wallet = user["walletAddress"]
    return {
        "walletAddress": wallet,
        "role": "admin" if is_admin(wallet) else "user",
        "shares": user.get("shares", 0.0),
        "allocation": user.get("allocation", 0.0),
        "totalDeposited": user.get("totalDeposited", 0.0),
        "totalWithdrawn": user.get("totalWithdrawn", 0.0),
        "holdings": user.get("holdings", {}),
        "joinedDate": user.get("joinedDate").isoformat() if user.get("joinedDate") else None,
        "isActive": user.get("isActive", True)
    }


# ── Pool Share State ────────────────────────────────────────────────────────

def get_pool_state() -> Dict:
    doc = pool_state_collection.find_one({"_id": "pool"})
    if not doc:
        return {"totalShares": 0, "initialized": None,
                "lastNav": None, "lastPoolValue": None, "navUpdatedAt": None}
    return {
        "totalShares": doc.get("totalShares", 0),
        "initialized": doc.get("initialized"),
        "lastNav": doc.get("lastNav"),
        "lastPoolValue": doc.get("lastPoolValue"),
        "navUpdatedAt": doc.get("navUpdatedAt"),
    }


# ── NAV snapshotting ────────────────────────────────────────────────────────
# A deposit must be priced at the NAV that existed *before* it landed. The old
# code fell back to NAV $1.00 whenever it could not work one out, which silently
# minted shares at the wrong price and moved every holder's P&L. We now keep a
# rolling snapshot of the last known-good NAV so there is always a sane price to
# fall back on, and refuse to guess when there isn't.

NAV_SANITY_FACTOR = 1.5   # reject a snapshot >50% away from the last one


def _snapshot_nav(total_pool_value: float, force: bool = False) -> Optional[float]:
    """Persist the current NAV on pool_state. Returns the NAV stored, or None.

    `total_pool_value` must be a live, real pool value. Garbage values (<= 0)
    are ignored, and a value that would move NAV by more than NAV_SANITY_FACTOR
    is rejected unless `force` is set (initialize / recalibrate).
    """
    try:
        total_pool_value = float(total_pool_value or 0)
    except (TypeError, ValueError):
        return None
    if total_pool_value <= 0:
        return None

    doc = pool_state_collection.find_one({"_id": "pool"})
    if not doc:
        return None
    total_shares = float(doc.get("totalShares", 0) or 0)
    if total_shares <= 0:
        return None

    nav = total_pool_value / total_shares
    if nav <= 0:
        return None

    prev = doc.get("lastNav")
    if not force and prev and float(prev) > 0:
        ratio = nav / float(prev)
        if ratio > NAV_SANITY_FACTOR or ratio < (1.0 / NAV_SANITY_FACTOR):
            return None

    pool_state_collection.update_one(
        {"_id": "pool"},
        {"$set": {
            "lastNav": nav,
            "lastPoolValue": total_pool_value,
            "navUpdatedAt": datetime.utcnow(),
        }},
    )
    return nav


def _resolve_deposit_nav(pre_deposit_value: float, total_shares: float) -> tuple:
    """Work out the NAV a deposit should be priced at.

    Returns (nav, source). Raises ValueError rather than guessing $1.00 when the
    pool already holds shares but no NAV can be established — minting at the
    wrong NAV is worse than failing the deposit.

    A "live" pool value is still just a client-supplied number — if the
    client's crypto/price fetch silently degraded (e.g. returned $0 for
    holdings instead of failing), it can produce a wildly wrong NAV and
    over/under-mint shares. Sanity-check a live value against the last known
    snapshot using the same NAV_SANITY_FACTOR bound used for snapshots
    themselves; a live value outside that band is rejected in favour of the
    snapshot (real fairness bug fixed 2026-10-22: a $5 self-service deposit
    was priced off a "pool value" that only counted USDC cash, not crypto
    holdings, minting ~140x too many shares).
    """
    if total_shares <= 0:
        # Genuinely the first money in: NAV is $1.00 by definition.
        return 1.0, "bootstrap"

    last_nav = get_pool_state().get("lastNav")
    has_last_nav = bool(last_nav and float(last_nav) > 0)

    if pre_deposit_value and pre_deposit_value > 0:
        live_nav = pre_deposit_value / total_shares
        if has_last_nav:
            ratio = live_nav / float(last_nav)
            if ratio > NAV_SANITY_FACTOR or ratio < (1.0 / NAV_SANITY_FACTOR):
                # Live value disagrees with the last snapshot by more than the
                # sanity band — trust the snapshot, not the live fetch.
                return float(last_nav), "last_snapshot_rejected_live"
        return live_nav, "live"

    if has_last_nav:
        return float(last_nav), "last_snapshot"

    raise ValueError(
        "Cannot price this deposit: no live pool value supplied and no NAV "
        "snapshot available. Open the admin dashboard (which refreshes the NAV "
        "snapshot) and try again."
    )


def get_user_shares_total() -> float:
    """Sum of shares held by non-admin users only.
    Used for diagnostics.  For NAV and allocation calculations, always use
    pool.totalShares which includes the admin's pre-existing capital
    (phantom shares from initialize_pool)."""
    pipeline = [
        {"$match": {"isActive": True, "shares": {"$gt": 0},
                     "walletAddress": {"$nin": ADMIN_WALLETS}}},
        {"$group": {"_id": None, "total": {"$sum": "$shares"}}}
    ]
    result = list(users_collection.aggregate(pipeline))
    return result[0]["total"] if result else 0.0


def initialize_pool(total_pool_value: float) -> Dict:
    existing = pool_state_collection.find_one({"_id": "pool"})
    if existing:
        return {
            "success": True,
            "totalShares": existing["totalShares"],
            "nav": 1.0,
            "alreadyInitialized": True
        }

    pool_state_collection.insert_one({
        "_id": "pool",
        "totalShares": total_pool_value,
        "initialized": datetime.utcnow(),
        "lastNav": 1.0,
        "lastPoolValue": total_pool_value,
        "navUpdatedAt": datetime.utcnow(),
    })

    return {
        "success": True,
        "totalShares": total_pool_value,
        "nav": 1.0,
        "alreadyInitialized": False
    }


def recalibrate_pool(total_pool_value: float) -> Dict:
    """Snapshot the pool: reset every user's deposit to their current value.

    Calculates each user's current share value, then sets:
      - totalDeposited = current value  (P&L resets to 0%)
      - shares = current value          (NAV resets to $1.00)
      - totalShares = total_pool_value

    After this, every user's P&L starts fresh from their actual position.
    """
    pool = get_pool_state()
    old_total_shares = pool["totalShares"]
    old_nav = (total_pool_value / old_total_shares) if old_total_shares > 0 else 1.0

    non_admin_users = list(users_collection.find({
        "isActive": True,
        "walletAddress": {"$nin": ADMIN_WALLETS}
    }))

    total_user_value = 0.0

    # Set each user's deposited = their current share value (P&L → 0%)
    for user in non_admin_users:
        old_shares = user.get("shares", 0.0)
        current_value = old_shares * old_nav
        allocation = (current_value / total_pool_value * 100) if total_pool_value > 0 else 0
        total_user_value += current_value

        users_collection.update_one(
            {"walletAddress": user["walletAddress"]},
            {"$set": {
                "totalDeposited": round(current_value, 2),
                "shares": current_value,
                "allocation": round(allocation, 2)
            }}
        )

    # Reset pool totalShares = current pool value (NAV → $1.00)
    pool_state_collection.update_one(
        {"_id": "pool"},
        {"$set": {
            "totalShares": total_pool_value,
            "recalibrated": datetime.utcnow(),
            "lastNav": 1.0,
            "lastPoolValue": total_pool_value,
            "navUpdatedAt": datetime.utcnow(),
        }},
        upsert=True
    )

    admin_capital = total_pool_value - total_user_value

    return {
        "success": True,
        "totalShares": total_pool_value,
        "nav": 1.0,
        "adminCapital": round(admin_capital, 2),
        "totalUserValue": round(total_user_value, 2),
        "usersRecalibrated": len(non_admin_users)
    }


def get_nav(total_pool_value: float) -> float:
    pool = get_pool_state()
    total_shares = pool["totalShares"]
    if total_shares <= 0 or total_pool_value <= 0:
        return 1.0
    return total_pool_value / total_shares


# ── User Position ───────────────────────────────────────────────────────────

def get_user_position(wallet_address: str, total_pool_value: float) -> Dict:
    user = users_collection.find_one({"walletAddress": wallet_address})
    if not user:
        return {
            "shares": 0, "nav": 1.0, "currentValue": 0,
            "allocation": 0, "totalDeposited": 0, "totalWithdrawn": 0
        }

    pool = get_pool_state()
    total_shares = pool["totalShares"]
    user_shares = user.get("shares", 0.0)
    nav = total_pool_value / total_shares if total_shares > 0 else 1.0

    return {
        "shares": user_shares,
        "nav": nav,
        "currentValue": user_shares * nav,
        "allocation": (user_shares / total_shares * 100) if total_shares > 0 else 0,
        "totalDeposited": user.get("totalDeposited", 0.0),
        # P&L must be (currentValue + totalWithdrawn) - totalDeposited, not just
        # currentValue - totalDeposited — totalDeposited is a lifetime gross
        # figure that's never reduced by a withdrawal, so money already taken
        # out would otherwise look like a loss instead of realized value.
        "totalWithdrawn": user.get("totalWithdrawn", 0.0)
    }


def get_user_portfolio(wallet_address: str) -> Optional[Dict]:
    user = users_collection.find_one({"walletAddress": wallet_address})
    if not user:
        return None

    wallet = user["walletAddress"]
    return {
        "walletAddress": wallet,
        "role": "admin" if is_admin(wallet) else "user",
        "shares": user.get("shares", 0.0),
        "allocation": user.get("allocation", 0.0),
        "totalDeposited": user.get("totalDeposited", 0.0),
        "holdings": user.get("holdings", {}),
        "joinedDate": user.get("joinedDate").isoformat() if user.get("joinedDate") else None
    }


def get_user_deposits(wallet_address: str) -> List[Dict]:
    cursor = deposits_collection.find(
        {"userId": wallet_address},
        {"_id": 0, "userId": 0}
    ).sort("timestamp", -1)

    deposits = []
    for doc in cursor:
        d = dict(doc)
        if "timestamp" in d and d["timestamp"]:
            d["timestamp"] = d["timestamp"].isoformat()
        deposits.append(d)
    return deposits


# ── On-chain Deposit Verification ───────────────────────────────────────────
# A wallet's signAndSendTransaction() only guarantees a transaction was
# signed and broadcast — not that it was ever confirmed. On Solana, a
# transaction can be silently dropped (e.g. its blockhash expires before any
# validator includes it) with no error surfaced to the app, yet the caller
# still gets back a perfectly valid-looking signature. Confirmed live on
# 2026-10-22: a self-service deposit was recorded and credited ~430 pool
# shares (~$350) for a transaction that does not exist anywhere on the
# Solana ledger — no USDC ever arrived. This verifies the transaction
# actually landed and moved the claimed amount before any shares are issued.

def _solana_rpc(method: str, params: list, timeout: int = 10) -> Dict:
    """Minimal stdlib-only Solana JSON-RPC call. Tries Helius first (if
    configured), falls back to the public RPC on any failure."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    endpoints = [_SOLANA_RPC_PRIMARY]
    if _SOLANA_RPC_PRIMARY != _SOLANA_RPC_FALLBACK:
        endpoints.append(_SOLANA_RPC_FALLBACK)
    last_error = None
    for url in endpoints:
        try:
            req = urllib.request.Request(
                url, data=body, headers={"Content-Type": "application/json"}, method="POST"
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except Exception as e:
            last_error = e
    raise last_error


def verify_onchain_usdc_deposit(tx_hash: str, sender_wallet: str, claimed_amount: float) -> Tuple[bool, Optional[str]]:
    """Confirm a self-service deposit's signature actually exists on-chain,
    succeeded, and moved at least `claimed_amount` USDC into POOL_WALLET.
    Returns (is_valid, error_message)."""
    if not tx_hash or len(str(tx_hash)) < 64:
        return False, "Invalid transaction signature"

    try:
        resp = _solana_rpc(
            "getTransaction",
            [tx_hash, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
        )
    except Exception:
        return False, "Could not reach Solana to verify this transaction. Please try again shortly."

    result = resp.get("result")
    if not result:
        return False, (
            "Transaction not found on-chain. If you just sent it, it may still be "
            "confirming — wait a few seconds and try again. If it keeps failing, "
            "the transfer likely didn't go through and no USDC left your wallet."
        )

    if result.get("meta", {}).get("err") is not None:
        return False, "This transaction failed on-chain — no USDC was transferred."

    meta = result.get("meta", {})
    pre_balances = {b.get("owner"): b for b in meta.get("preTokenBalances", []) if b.get("mint") == USDC_MINT}
    post_balances = {b.get("owner"): b for b in meta.get("postTokenBalances", []) if b.get("mint") == USDC_MINT}

    def _ui_amount(balances: dict, owner: str) -> float:
        return (balances.get(owner, {}).get("uiTokenAmount", {}) or {}).get("uiAmount") or 0

    pool_delta = _ui_amount(post_balances, POOL_WALLET) - _ui_amount(pre_balances, POOL_WALLET)
    if pool_delta <= 0:
        return False, "This transaction didn't transfer any USDC into the BUDJU pool wallet."

    if pool_delta < claimed_amount - 0.01:
        return False, (
            f"On-chain transfer (${pool_delta:.2f} USDC) is less than the claimed "
            f"deposit (${claimed_amount:.2f}). Not recording a deposit larger than "
            f"what actually arrived."
        )

    # Confirm the funds actually came from the wallet claiming the deposit —
    # otherwise anyone could replay someone else's real deposit signature.
    # The sender must appear in the transaction's own USDC balance deltas
    # with a decrease; absence from those deltas is just as suspicious as a
    # non-negative delta (it means this signature moved USDC into the pool
    # from someone else entirely).
    sender_delta = _ui_amount(post_balances, sender_wallet) - _ui_amount(pre_balances, sender_wallet)
    if sender_delta >= 0:
        return False, "This transaction wasn't sent from your wallet."

    return True, None


# ── Deposit with Share Issuance ─────────────────────────────────────────────

def record_deposit(wallet_address: str, amount: float, tx_hash: str,
                   total_pool_value: float, currency: str = "USDC",
                   value_includes_deposit: bool = True) -> Dict:
    """Record a deposit and issue shares at the PRE-deposit NAV.

    `value_includes_deposit` says whether `total_pool_value` already contains
    this deposit:
      True  — admin records a deposit after the money has landed in Swyftx, so
              the live pool value includes it and we subtract it back out.
      False — self-service Phantom deposit. The USDC went on-chain to
              POOL_WALLET, so the Swyftx-derived pool value does NOT include it
              and must be used as-is.
    Getting this wrong (or passing 0) is what used to mint shares at NAV $1.00
    and move every holder's P&L the moment a deposit was recorded.
    """
    user = users_collection.find_one({"walletAddress": wallet_address})
    if not user:
        raise ValueError("User not found")

    # Guard against the same on-chain signature being recorded twice (e.g. a
    # resubmitted/replayed txHash double-minting shares for one real transfer).
    if deposits_collection.find_one({"txHash": tx_hash, "status": {"$ne": "voided"}}):
        raise ValueError("This transaction has already been recorded as a deposit.")

    # Idempotency guard: block an identical deposit recorded in the last 5 minutes
    # (prevents accidental double-clicks / retries from minting phantom shares).
    duplicate = deposits_collection.find_one({
        "userId": wallet_address,
        "amount": amount,
        "currency": currency,
        "status": {"$ne": "voided"},
        "timestamp": {"$gte": datetime.utcnow() - timedelta(minutes=5)},
    })
    if duplicate:
        raise ValueError("Duplicate deposit blocked: an identical deposit was recorded in the last 5 minutes.")

    pool = get_pool_state()
    if pool["totalShares"] <= 0:
        # Only bootstrap the pool from a real pool value. A 0/blank value here
        # would create a pool whose NAV is meaningless.
        if total_pool_value and total_pool_value > 0:
            initialize_pool(total_pool_value)
            pool = get_pool_state()

    try:
        supplied_value = float(total_pool_value or 0)
    except (TypeError, ValueError):
        supplied_value = 0.0

    if supplied_value > 0 and value_includes_deposit:
        pre_deposit_value = supplied_value - amount
    else:
        pre_deposit_value = supplied_value

    nav, nav_source = _resolve_deposit_nav(pre_deposit_value, pool["totalShares"])

    shares_issued = amount / nav

    deposit = {
        "userId": wallet_address,
        "amount": amount,
        "currency": currency,
        "txHash": tx_hash,
        "shares": shares_issued,
        "nav": nav,
        "navSource": nav_source,
        "valueIncludesDeposit": value_includes_deposit,
        "poolValueAtDeposit": supplied_value or None,
        "timestamp": datetime.utcnow(),
        "status": "completed"
    }
    deposits_collection.insert_one(deposit)

    pool_state_collection.update_one(
        {"_id": "pool"},
        {"$inc": {"totalShares": shares_issued}}
    )

    new_total_deposited = user.get("totalDeposited", 0.0) + amount
    new_shares = user.get("shares", 0.0) + shares_issued
    users_collection.update_one(
        {"walletAddress": wallet_address},
        {"$set": {
            "totalDeposited": new_total_deposited,
            "shares": new_shares
        }}
    )

    _recalculate_allocations()

    # NAV is unchanged by a deposit: new shares were priced at the old NAV, so
    # post-deposit pool value / post-deposit shares == nav. Re-snapshot it so
    # the next deposit has a fresh fallback even if no admin page is opened.
    _snapshot_nav(nav * (pool["totalShares"] + shares_issued), force=True)

    return {
        "success": True,
        "shares": shares_issued,
        "nav": nav,
        "navSource": nav_source,
        "totalShares": pool["totalShares"] + shares_issued,
        "newTotalDeposited": new_total_deposited,
        "userShares": new_shares
    }


def record_withdrawal(wallet_address: str, amount: float, total_pool_value: float,
                      currency: str = "USDC") -> Dict:
    """Record a withdrawal — burns shares proportional to amount at current NAV."""
    user = users_collection.find_one({"walletAddress": wallet_address})
    if not user:
        raise ValueError("User not found")

    pool = get_pool_state()
    total_shares = pool.get("totalShares", 0)
    if total_shares <= 0:
        raise ValueError("Pool not initialized")

    # Snapshot the PRE-withdrawal NAV. The live total_pool_value passed in is
    # post-withdrawal (the money has already left Swyftx by the time the admin
    # records it), so add the amount back — mirrors record_deposit's
    # pre_deposit_value = total_pool_value - amount. Using the collapsed
    # post-withdrawal value here would over-burn shares and drift NAV.
    pre_withdrawal_value = total_pool_value + amount
    nav = pre_withdrawal_value / total_shares if total_shares > 0 else 1.0
    shares_to_burn = amount / nav
    user_shares = user.get("shares", 0.0)

    if shares_to_burn > user_shares:
        shares_to_burn = user_shares

    withdrawal = {
        "userId": wallet_address,
        "amount": amount,
        "currency": currency,
        "shares": shares_to_burn,
        "nav": nav,
        "timestamp": datetime.utcnow(),
        "status": "completed",
    }
    withdrawals_collection.insert_one(withdrawal)

    pool_state_collection.update_one(
        {"_id": "pool"},
        {"$inc": {"totalShares": -shares_to_burn}}
    )

    new_shares = max(0, user_shares - shares_to_burn)
    total_withdrawn = user.get("totalWithdrawn", 0.0) + amount
    users_collection.update_one(
        {"walletAddress": wallet_address},
        {"$set": {
            "shares": new_shares,
            "totalWithdrawn": total_withdrawn,
        }}
    )

    _recalculate_allocations()

    _snapshot_nav(nav * (total_shares - shares_to_burn), force=True)

    return {
        "success": True,
        "shares_burned": shares_to_burn,
        "nav": nav,
        "totalShares": total_shares - shares_to_burn,
        "newTotalWithdrawn": total_withdrawn,
        "userShares": new_shares,
    }


def correct_unrecorded_withdrawal(admin_wallet, amount, current_pool_value,
                                  dry_run=True, marker="admin_correction_2026_07_16"):
    """One-off, IDEMPOTENT correction for a withdrawal that was never recorded.

    Reconstructs the pre-withdrawal NAV = (current_pool_value + amount)/shares,
    burns ONLY the admin's shares at that NAV, which restores NAV and every
    other holder's dollar value to pre-withdrawal levels.

    dry_run=True (default) computes + returns the full before/after report and
    writes NOTHING. Applies only when dry_run=False AND not already applied.
    """
    from withdrawal_math import reconstruct

    pool = get_pool_state()
    total_shares = pool.get("totalShares", 0)
    if total_shares <= 0:
        raise ValueError("Pool not initialized")

    admin = users_collection.find_one({"walletAddress": admin_wallet})
    if not admin:
        raise ValueError("Admin wallet not found")
    admin_shares = float(admin.get("shares", 0.0))

    already = withdrawals_collection.find_one({"txHash": marker}) is not None

    r = reconstruct(current_pool_value, total_shares, amount, admin_shares)
    burn = r["sharesToBurn"]
    current_nav = r["currentNav"]
    restored_nav = r["restoredNav"]
    admin_set = set(ADMIN_WALLETS)

    holders = list(users_collection.find({"isActive": True}))
    report = []
    for u in holders:
        w = u.get("walletAddress")
        sh = float(u.get("shares", 0.0))
        new_sh = (sh - burn) if (w == admin_wallet) else sh
        report.append({
            "wallet": w,
            "isAdmin": w in admin_set,
            "sharesBefore": round(sh, 6),
            "sharesAfter": round(new_sh, 6),
            "valueBefore": round(sh * current_nav, 2),
            "valueAfter": round(new_sh * restored_nav, 2),
            "totalDeposited": round(float(u.get("totalDeposited", 0.0)), 2),
        })

    result = {
        "dryRun": dry_run,
        "alreadyApplied": already,
        "amount": round(amount, 2),
        "currentPoolValue": round(current_pool_value, 2),
        "totalShares": round(total_shares, 6),
        "adminShares": round(admin_shares, 6),
        "adminCoversAmount": (admin_shares * r["preWithdrawalNav"]) >= (amount - 0.01),
        "currentNav": round(current_nav, 6),
        "preWithdrawalNav": round(r["preWithdrawalNav"], 6),
        "restoredNav": round(restored_nav, 6),
        "sharesToBurn": round(burn, 6),
        "newTotalShares": round(r["newTotalShares"], 6),
        "holders": report,
    }

    if dry_run or already:
        return result

    # ── APPLY — only reached when dry_run=False and not already applied ──
    pool_state_collection.update_one({"_id": "pool"}, {"$inc": {"totalShares": -burn}})
    users_collection.update_one(
        {"walletAddress": admin_wallet},
        {"$inc": {"shares": -burn, "totalWithdrawn": amount}},
    )
    withdrawals_collection.insert_one({
        "userId": admin_wallet, "amount": amount, "currency": "AUD",
        "shares": burn, "nav": r["preWithdrawalNav"], "timestamp": datetime.utcnow(),
        "status": "completed", "txHash": marker,
        "note": "One-off correction for unrecorded 2026-07-16 withdrawal",
    })
    _recalculate_allocations()
    result["applied"] = True
    return result


def _recalculate_allocations():
    pool = get_pool_state()
    total_shares = pool["totalShares"]
    if total_shares <= 0:
        return

    users = list(users_collection.find({
        "isActive": True, "shares": {"$gt": 0},
        "walletAddress": {"$nin": ADMIN_WALLETS}
    }))
    for user in users:
        user_shares = user.get("shares", 0.0)
        allocation = (user_shares / total_shares) * 100.0
        users_collection.update_one(
            {"walletAddress": user["walletAddress"]},
            {"$set": {"allocation": allocation}}
        )


def record_trade(coin: str, trade_type: str, amount: float, price: float,
                  user_allocations: Dict[str, float],
                  swyftx_id: str = None, trade_timestamp: str = None) -> Dict:
    trade = {
        "coin": coin,
        "type": trade_type,
        "amount": amount,
        "price": price,
        "timestamp": datetime.fromisoformat(trade_timestamp.replace('Z', '+00:00')) if trade_timestamp else datetime.utcnow(),
        "userAllocations": user_allocations
    }
    if swyftx_id:
        trade["swyftxId"] = swyftx_id

    trade_id = trades_collection.insert_one(trade).inserted_id

    for wallet_address, allocation_pct in user_allocations.items():
        user_share = amount * (allocation_pct / 100.0)

        if trade_type == 'buy':
            users_collection.update_one(
                {"walletAddress": wallet_address},
                {"$inc": {f"holdings.{coin}": user_share}}
            )
        elif trade_type == 'sell':
            users_collection.update_one(
                {"walletAddress": wallet_address},
                {"$inc": {f"holdings.{coin}": -user_share}}
            )

    return {
        "success": True,
        "tradeId": str(trade_id),
        "usersUpdated": len(user_allocations)
    }


# Assets that are funding/cash rather than tradeable positions (excluded from coin cards)
FUNDING_ASSETS = {"USDC", "USD", "AUD", "AUDT", "USDT", "USDC.E"}


def attach_server_prices(result: Dict) -> Dict:
    """Give every coin in a Coin Stats reply a server-side price, so the screen never shows $0.00 just because the browser's own price feed missed a coin."""
    try:
        coins = (result or {}).get("coins") or []
        codes = [c["coin"] for c in coins if c.get("coin")]
        if codes:
            prices = get_prices_for_coins(codes)
            for c in coins:
                px = prices.get(str(c.get("coin", "")).upper())
                if px:
                    c["serverPrice"] = px
    except Exception as e:
        print(f"[coin-stats] server price attach error: {e}")
    return result


def get_coin_stats() -> Dict:
    """Read-only per-coin trading analytics aggregated from the trades collection.

    Returns average-cost (cost-basis) stats only. Current price / unrealized PnL
    are layered on the client with live prices, so this endpoint stays fast and
    price-source agnostic. USDC/AUD etc. are split out as `funding` (the AUD->USDC
    conversions that feed the bot), not treated as tradeable coins.
    """
    pipeline = [
        {"$match": {"coin": {"$ne": None}, "price": {"$gt": 0}, "amount": {"$gt": 0}}},
        {"$group": {
            "_id": "$coin",
            "buys": {"$sum": {"$cond": [{"$eq": ["$type", "buy"]}, 1, 0]}},
            "sells": {"$sum": {"$cond": [{"$eq": ["$type", "sell"]}, 1, 0]}},
            "qtyBought": {"$sum": {"$cond": [{"$eq": ["$type", "buy"]}, "$amount", 0]}},
            "qtySold": {"$sum": {"$cond": [{"$eq": ["$type", "sell"]}, "$amount", 0]}},
            "spent": {"$sum": {"$cond": [{"$eq": ["$type", "buy"]}, {"$multiply": ["$amount", "$price"]}, 0]}},
            "received": {"$sum": {"$cond": [{"$eq": ["$type", "sell"]}, {"$multiply": ["$amount", "$price"]}, 0]}},
            "cheapestBuy": {"$min": {"$cond": [{"$eq": ["$type", "buy"]}, "$price", None]}},
            "dearestBuy": {"$max": {"$cond": [{"$eq": ["$type", "buy"]}, "$price", None]}},
            "cheapestSell": {"$min": {"$cond": [{"$eq": ["$type", "sell"]}, "$price", None]}},
            "dearestSell": {"$max": {"$cond": [{"$eq": ["$type", "sell"]}, "$price", None]}},
            "firstTrade": {"$min": "$timestamp"},
            "lastTrade": {"$max": "$timestamp"},
        }},
        {"$sort": {"spent": -1}},
    ]

    rows = list(trades_collection.aggregate(pipeline))
    coins: List[Dict] = []
    funding: List[Dict] = []
    total_trades = 0

    for r in rows:
        coin = r["_id"]
        buys = int(r.get("buys", 0) or 0)
        sells = int(r.get("sells", 0) or 0)
        total = buys + sells
        total_trades += total

        qty_bought = float(r.get("qtyBought", 0) or 0)
        qty_sold = float(r.get("qtySold", 0) or 0)
        qty_held = qty_bought - qty_sold
        spent = float(r.get("spent", 0) or 0)
        received = float(r.get("received", 0) or 0)
        avg_cost = (spent / qty_bought) if qty_bought > 0 else 0.0
        # Average-cost realized PnL: sale proceeds minus cost of the qty sold
        realized = (received - (qty_sold * avg_cost)) if qty_bought > 0 else received

        first_ts = r.get("firstTrade")
        last_ts = r.get("lastTrade")
        per_week = 0.0
        try:
            if isinstance(first_ts, datetime) and isinstance(last_ts, datetime):
                span_days = max((last_ts - first_ts).total_seconds() / 86400.0, 1.0)
                per_week = round(total / span_days * 7, 1)
        except Exception:
            per_week = 0.0

        entry = {
            "coin": coin,
            "buys": buys,
            "sells": sells,
            "qtyBought": qty_bought,
            "qtySold": qty_sold,
            "qtyHeld": qty_held,
            "spent": round(spent, 2),
            "received": round(received, 2),
            "avgCost": avg_cost,
            "cheapestBuy": r.get("cheapestBuy"),
            "dearestBuy": r.get("dearestBuy"),
            "cheapestSell": r.get("cheapestSell"),
            "dearestSell": r.get("dearestSell"),
            "realizedPnL": round(realized, 2),
            "tradesPerWeek": per_week,
            "firstTrade": first_ts.isoformat() + "Z" if isinstance(first_ts, datetime) else first_ts,
            "lastTrade": last_ts.isoformat() + "Z" if isinstance(last_ts, datetime) else last_ts,
            # No buys but holdings/sells exist => transferred in from an outside wallet,
            # so the cost basis (and therefore PnL) is only partial. Flag it, don't lie.
            "costBasisPartial": (qty_bought <= 0 and sells > 0) or (qty_held < -1e-9),
        }

        if str(coin).upper() in FUNDING_ASSETS:
            entry["isFunding"] = True
            funding.append(entry)
        else:
            coins.append(entry)

    return {
        "generatedAt": datetime.utcnow().isoformat() + "Z",
        "totalTrades": total_trades,
        "coinCount": len(coins),
        "coins": coins,
        "funding": funding,
    }


def get_coin_trades(coin: str, limit: int = 500) -> Dict:
    """Individual buy/sell points for one coin, oldest first — for the detail chart."""
    cursor = (
        trades_collection.find(
            {"coin": coin, "price": {"$gt": 0}, "amount": {"$gt": 0}},
            {"_id": 0, "type": 1, "price": 1, "amount": 1, "timestamp": 1},
        )
        .sort("timestamp", 1)
        .limit(limit)
    )
    trades = []
    for d in cursor:
        ts = d.get("timestamp")
        trades.append({
            "t": ts.isoformat() + "Z" if isinstance(ts, datetime) else ts,
            "side": d.get("type"),
            "price": float(d.get("price", 0) or 0),
            "qty": float(d.get("amount", 0) or 0),
        })
    return {"coin": coin, "count": len(trades), "trades": trades}


# ── Coin stats by wallet (Mine / Everyone) ───────────────────────────────
# Maths and ledger selection live in coin_stats.py (pure, tested).

def _find_pool_trades():
    return trades_collection.find({"coin": {"$ne": None}, "price": {"$gt": 0}, "amount": {"$gt": 0}})


def _find_user_trades(wallet: Optional[str]):
    query: Dict = {"coin": {"$ne": None}, "price": {"$gt": 0}, "quantity": {"$gt": 0}}
    if wallet:
        query["walletAddress"] = wallet
    return user_trades_collection.find(query)


def get_coin_stats_scoped(scope: str, wallet: str = None) -> Dict:
    """Coin stats for one wallet ("mine") or every wallet combined ("everyone")."""
    from coin_stats import ledger_rows, coin_stats_from_rows
    rows = ledger_rows(scope, wallet, ADMIN_WALLETS, _find_pool_trades, _find_user_trades)
    return coin_stats_from_rows(rows, FUNDING_ASSETS)


def get_coin_trades_scoped(coin: str, scope: str, wallet: str = None, limit: int = 500) -> Dict:
    from coin_stats import ledger_rows
    rows = [r for r in ledger_rows(scope, wallet, ADMIN_WALLETS, _find_pool_trades, _find_user_trades) if r["coin"] == coin]
    rows.sort(key=lambda r: r["ts"] if isinstance(r["ts"], datetime) else datetime.min)
    trades = [{
        "t": r["ts"].isoformat() + "Z" if isinstance(r["ts"], datetime) else r["ts"],
        "side": r["side"], "price": r["price"], "qty": r["qty"],
    } for r in rows[:limit]]
    return {"coin": coin, "count": len(trades), "trades": trades}


# ── BUDJU membership: 10M BUDJU + a connected Swyftx key ─────────────────
_MEMBER_CACHE: Dict[str, tuple] = {}
_MEMBER_TTL_S = 600  # re-check the on-chain balance at most every 10 min per wallet


def is_budju_member(wallet_address: str) -> bool:
    """A BUDJU user = holds the gate amount of BUDJU AND has a Swyftx key
    connected (admins always count). Used for member-only views. The chain
    check is cached; if the chain lookup itself fails we fall back to "has a
    key" rather than locking real members out of read-only views."""
    if not wallet_address:
        return False
    if wallet_address in ADMIN_WALLETS:
        return True
    now = time.time()
    hit = _MEMBER_CACHE.get(wallet_address)
    if hit and now < hit[1]:
        return hit[0]
    has_key = user_exchange_keys_collection.find_one(
        {"walletAddress": wallet_address, "encryptedApiKey": {"$exists": True}}, {"_id": 1}
    ) is not None
    result = False
    if has_key:
        try:
            result = check_budju_gate(wallet_address)[0]
        except Exception as e:
            print(f"[member] gate lookup failed for {wallet_address[:8]}, falling back to key-on-file: {e}")
            result = True
    _MEMBER_CACHE[wallet_address] = (result, now + _MEMBER_TTL_S)
    return result


def get_deposit_summary(wallet: str = None) -> Dict:
    """Deposit totals + the deposit list in one call. Defaults to the admin's
    own deposits (userId in ADMIN_WALLETS) so it's correct regardless of which
    admin wallet is connected and excludes the small public users. Pass a
    specific wallet to scope to it. Totals exclude voided; list includes voided."""
    if wallet:
        query = {"userId": wallet}
    else:
        query = {"userId": {"$in": ADMIN_WALLETS}}
    deposits: List[Dict] = []
    total = 0.0
    count = 0
    by_currency: Dict[str, float] = {}
    for doc in deposits_collection.find(query, {"_id": 0, "userId": 0}).sort("timestamp", -1):
        d = dict(doc)
        ts = d.get("timestamp")
        if isinstance(ts, datetime):
            d["timestamp"] = ts.isoformat() + "Z"
        if isinstance(d.get("voidedAt"), datetime):
            d["voidedAt"] = d["voidedAt"].isoformat() + "Z"
        deposits.append(d)
        if d.get("status") != "voided":
            amt = float(d.get("amount", 0) or 0)
            total += amt
            count += 1
            ccy = d.get("currency", "USDC")
            by_currency[ccy] = by_currency.get(ccy, 0.0) + amt
    return {
        "totalDeposited": round(total, 2),
        "count": count,
        "byCurrency": {k: round(v, 2) for k, v in by_currency.items()},
        "deposits": deposits,
    }


def void_deposit(tx_hash: str) -> Dict:
    """Void a deposit (e.g. an accidental duplicate): reverse its shares from
    the pool and the user, decrement totalDeposited, and mark it voided.
    Soft-delete (status='voided') so it stays auditable."""
    dep = deposits_collection.find_one({"txHash": tx_hash})
    if not dep:
        raise ValueError("Deposit not found")
    if dep.get("status") == "voided":
        raise ValueError("Deposit already voided")

    shares = float(dep.get("shares", 0) or 0)
    amount = float(dep.get("amount", 0) or 0)
    user_id = dep.get("userId")

    pool_state_collection.update_one({"_id": "pool"}, {"$inc": {"totalShares": -shares}})
    if user_id:
        users_collection.update_one(
            {"walletAddress": user_id},
            {"$inc": {"shares": -shares, "totalDeposited": -amount}},
        )
    deposits_collection.update_one(
        {"txHash": tx_hash},
        {"$set": {"status": "voided", "voidedAt": datetime.utcnow()}},
    )
    _recalculate_allocations()

    pool = get_pool_state()
    return {
        "success": True,
        "voided": {"txHash": tx_hash, "amount": round(amount, 2), "shares": round(shares, 4)},
        "totalShares": pool.get("totalShares", 0),
    }


def reprice_deposit(tx_hash: str, correct_nav: float, dry_run: bool = True) -> Dict:
    """Re-issue a deposit's shares at the correct NAV.

    Use this to repair a deposit that was minted at the wrong NAV (e.g. the
    self-service Phantom deposits that fell back to NAV $1.00 and instantly
    shifted every holder's P&L). Adjusts the user's shares and the pool's
    totalShares by the difference — `amount` and `totalDeposited` are untouched
    because the money itself was correct.

    Always run with dry_run=True first and check the numbers.
    """
    if not correct_nav or correct_nav <= 0:
        raise ValueError("correct_nav must be greater than 0")

    dep = deposits_collection.find_one({"txHash": tx_hash})
    if not dep:
        raise ValueError("Deposit not found")
    if dep.get("status") == "voided":
        raise ValueError("Deposit is voided — nothing to reprice")

    amount = float(dep.get("amount", 0) or 0)
    old_shares = float(dep.get("shares", 0) or 0)
    old_nav = float(dep.get("nav", 0) or 0)
    user_id = dep.get("userId")
    if amount <= 0 or not user_id:
        raise ValueError("Deposit has no amount or user — cannot reprice")

    new_shares = amount / correct_nav
    delta = new_shares - old_shares

    pool = get_pool_state()
    result = {
        "txHash": tx_hash,
        "wallet": user_id,
        "amount": round(amount, 2),
        "oldNav": round(old_nav, 6),
        "newNav": round(correct_nav, 6),
        "oldShares": round(old_shares, 4),
        "newShares": round(new_shares, 4),
        "sharesDelta": round(delta, 4),
        "totalSharesBefore": round(float(pool.get("totalShares", 0) or 0), 4),
        "totalSharesAfter": round(float(pool.get("totalShares", 0) or 0) + delta, 4),
        "dryRun": dry_run,
    }

    if dry_run:
        result["success"] = True
        result["applied"] = False
        return result

    pool_state_collection.update_one({"_id": "pool"}, {"$inc": {"totalShares": delta}})
    users_collection.update_one({"walletAddress": user_id}, {"$inc": {"shares": delta}})
    deposits_collection.update_one(
        {"txHash": tx_hash},
        {"$set": {
            "shares": new_shares,
            "nav": correct_nav,
            "navSource": "repriced",
            "repricedAt": datetime.utcnow(),
            "repricedFrom": {"nav": old_nav, "shares": old_shares},
        }},
    )
    _recalculate_allocations()

    # The deposit that's being repriced is almost always the SAME deposit that
    # just force-wrote a wrong lastNav into pool_state (via record_deposit's
    # own force=True snapshot at the bad NAV). If we don't repair that
    # snapshot here too, it's left poisoned: _resolve_deposit_nav() sanity-
    # checks future live NAVs against it, so the NEXT deposit's correct NAV
    # looks like an outlier against the broken snapshot, gets rejected, and
    # falls back to the broken snapshot value — silently reintroducing this
    # exact bug. Re-snapshotting at correct_nav is safe to run even when
    # delta == 0 (e.g. re-running this after the fix ships): it only touches
    # pool_state.lastNav/lastPoolValue, never shares or totalDeposited.
    new_total_shares = float(pool.get("totalShares", 0) or 0) + delta
    _snapshot_nav(correct_nav * new_total_shares, force=True)

    result["success"] = True
    result["applied"] = True
    return result


# ── BUDJU Desk: captured notes + daily briefs ───────────────────────────────

def save_desk_note(note: Dict) -> Dict:
    """Store a captured note (text / link / transcribed voice) for the nightly brief."""
    doc = {
        "type": note.get("type", "text"),
        "raw": note.get("raw", ""),
        "transcript": note.get("transcript"),
        "url": note.get("url"),
        "source": note.get("source", "telegram"),
        "createdAt": datetime.utcnow(),
    }
    res = desk_notes_collection.insert_one(doc)
    return {"success": True, "id": str(res.inserted_id)}


def get_recent_desk_notes(days: int = 5, limit: int = 60) -> List[Dict]:
    since = datetime.utcnow() - timedelta(days=days)
    cursor = desk_notes_collection.find(
        {"createdAt": {"$gte": since}}, {"_id": 0}
    ).sort("createdAt", -1).limit(limit)
    notes = []
    for d in cursor:
        d = dict(d)
        if isinstance(d.get("createdAt"), datetime):
            d["createdAt"] = d["createdAt"].isoformat() + "Z"
        notes.append(d)
    return notes


def _serialize_brief(doc: Dict, full: bool) -> Dict:
    d = dict(doc)
    d.pop("_id", None)
    if isinstance(d.get("createdAt"), datetime):
        d["createdAt"] = d["createdAt"].isoformat() + "Z"
    if not full:
        # Public-lite: omit position-specific intelligence
        d.pop("contradictions", None)
        d.pop("notesConsidered", None)
    return d


def save_desk_brief(brief: Dict) -> Dict:
    doc = dict(brief)
    doc["createdAt"] = datetime.utcnow()
    res = desk_briefs_collection.insert_one(doc)
    return {"success": True, "id": str(res.inserted_id)}


def get_latest_desk_brief(full: bool = False) -> Optional[Dict]:
    doc = desk_briefs_collection.find_one({}, sort=[("createdAt", -1)])
    return _serialize_brief(doc, full) if doc else None


def get_desk_briefs(limit: int = 14, full: bool = False) -> List[Dict]:
    cursor = desk_briefs_collection.find({}).sort("createdAt", -1).limit(limit)
    return [_serialize_brief(d, full) for d in cursor]


def get_all_active_users() -> List[Dict]:
    users = users_collection.find({"isActive": True})
    return [format_user_data(user) for user in users]


def get_leaderboard(total_pool_value: float) -> List[Dict]:
    pool = get_pool_state()
    total_shares = pool["totalShares"]
    nav = total_pool_value / total_shares if total_shares > 0 else 1.0

    users = list(users_collection.find({
        "isActive": True,
        "walletAddress": {"$nin": ADMIN_WALLETS}
    }))

    leaderboard = []
    for user in users:
        wallet = user["walletAddress"]
        user_shares = user.get("shares", 0.0)
        current_value = user_shares * nav
        allocation = (user_shares / total_shares * 100) if total_shares > 0 else 0

        last_deposit = deposits_collection.find_one(
            {"userId": wallet},
            sort=[("timestamp", -1)]
        )

        leaderboard.append({
            "walletAddress": wallet,
            "walletShort": wallet[:4] + "..." + wallet[-4:],
            "joinedDate": user.get("joinedDate").isoformat() if user.get("joinedDate") else None,
            "lastDeposit": last_deposit["timestamp"].isoformat() if last_deposit and last_deposit.get("timestamp") else None,
            "lastDepositAmount": last_deposit.get("amount", 0) if last_deposit else 0,
            "totalDeposited": user.get("totalDeposited", 0.0),
            "currentValue": round(current_value, 2),
            "allocation": round(allocation, 2),
            "shares": user_shares
        })

    leaderboard.sort(key=lambda x: x["currentValue"], reverse=True)

    for i, entry in enumerate(leaderboard):
        entry["rank"] = i + 1

    return leaderboard


def get_admin_stats(total_pool_value: float) -> Dict:
    pool = get_pool_state()
    total_shares = pool["totalShares"]
    nav = total_pool_value / total_shares if total_shares > 0 else 1.0

    # The admin dashboard polls this with a live Swyftx pool value — the best
    # regular source of truth for NAV. Keep the snapshot fresh so a later
    # self-service deposit has a correct price to fall back on.
    _snapshot_nav(total_pool_value)

    # User stats exclude admin wallets (admins manage the pool, not investors)
    non_admin_users = list(users_collection.find({
        "isActive": True,
        "walletAddress": {"$nin": ADMIN_WALLETS}
    }))
    user_count = len(non_admin_users)
    total_deposited = sum(u.get("totalDeposited", 0) for u in non_admin_users)
    total_value = sum(u.get("shares", 0) * nav for u in non_admin_users)

    # Combined P&L — the WHOLE pool's trading result, admin capital included.
    # Unlike totalUserDeposited/totalUserValue above (investors only), this
    # answers "has the pool as a whole made or lost money" across every
    # wallet. Must add back totalWithdrawn — it's never subtracted from
    # totalDeposited (same gross-vs-net issue as get_user_position()).
    all_active_users = list(users_collection.find({"isActive": True}))
    combined_deposited = sum(u.get("totalDeposited", 0) for u in all_active_users)
    combined_withdrawn = sum(u.get("totalWithdrawn", 0) for u in all_active_users)
    combined_value = sum(u.get("shares", 0) * nav for u in all_active_users)
    combined_pnl = combined_value + combined_withdrawn - combined_deposited

    last_dep = deposits_collection.find_one(sort=[("timestamp", -1)])
    last_user = users_collection.find_one(sort=[("joinedDate", -1)])
    trade_count = trades_collection.count_documents({})
    deposit_count = deposits_collection.count_documents({})
    withdrawal_count = withdrawals_collection.count_documents({})

    return {
        "userCount": user_count,
        "totalUserDeposited": round(total_deposited, 2),
        "totalUserValue": round(total_value, 2),
        "poolValue": round(total_pool_value, 2),
        "nav": round(nav, 6),
        "totalShares": round(total_shares, 2),
        "tradeCount": trade_count,
        "depositCount": deposit_count,
        "withdrawalCount": withdrawal_count,
        "lastDeposit": last_dep["timestamp"].isoformat() if last_dep and last_dep.get("timestamp") else None,
        "lastDepositWallet": (last_dep.get("userId", "")[:4] + "..." + last_dep.get("userId", "")[-4:]) if last_dep and len(last_dep.get("userId", "")) > 8 else None,
        "lastDepositAmount": last_dep.get("amount", 0) if last_dep else 0,
        "lastUserJoined": last_user.get("joinedDate").isoformat() if last_user and last_user.get("joinedDate") else None,
        "pnlPercent": round(((total_value / total_deposited) - 1) * 100, 2) if total_deposited > 0 else 0,
        "combinedDeposited": round(combined_deposited, 2),
        "combinedWithdrawn": round(combined_withdrawn, 2),
        "combinedValue": round(combined_value, 2),
        "combinedPnl": round(combined_pnl, 2),
        "combinedPnlPercent": round((combined_pnl / combined_deposited) * 100, 2) if combined_deposited > 0 else 0,
    }


def get_pool_nav_timeline() -> List[Dict]:
    """Reconstruct the pool's NAV over time from every deposit/withdrawal/reprice
    ever recorded (pool-wide, not scoped to one wallet). There's no stored daily
    NAV time series — each deposit/withdrawal already carries the NAV it was
    priced at, so this is real historical data, just sparse (one point per
    transaction). Wallet identity and dollar amounts are intentionally omitted —
    this endpoint is public and only exposes NAV + event type, nothing about
    who moved money or how much.
    """
    points: List[Dict] = []

    for dep in deposits_collection.find(
        {"status": {"$ne": "voided"}}, {"timestamp": 1, "nav": 1}
    ).sort("timestamp", 1):
        if not dep.get("timestamp") or not dep.get("nav"):
            continue
        points.append({
            "timestamp": dep["timestamp"].isoformat(),
            "nav": round(dep["nav"], 6),
            "type": "deposit",
        })

    for wd in withdrawals_collection.find(
        {"status": {"$ne": "voided"}}, {"timestamp": 1, "nav": 1}
    ).sort("timestamp", 1):
        if not wd.get("timestamp") or not wd.get("nav"):
            continue
        points.append({
            "timestamp": wd["timestamp"].isoformat(),
            "nav": round(wd["nav"], 6),
            "type": "withdrawal",
        })

    points.sort(key=lambda p: p["timestamp"])
    return points


def _short_wallet(addr: Optional[str]) -> str:
    return addr[:4] + "..." + addr[-4:] if addr and len(addr) > 8 else (addr or "")


def _pool_activity(skip_ids) -> List[Dict]:
    """The admin account's own buys/sells (the `trades` ledger)."""
    from activity_rows import pool_trade_activity
    admin = ADMIN_WALLETS[0] if ADMIN_WALLETS else None
    docs = trades_collection.find({"type": {"$in": ["buy", "sell"]}}).sort("timestamp", -1).limit(1500)
    return pool_trade_activity(docs, admin, _short_wallet(admin), skip_ids)


def get_all_transactions(wallet_address: str = None, is_admin_request: bool = False) -> List[Dict]:
    """The Activity feed — every deposit/withdrawal (live from each
    wallet's own Swyftx account, or an admin-entered manual override) plus
    every bot buy/sell, for the non-custodial per-wallet era.

    This used to read deposits_collection/withdrawals_collection/
    trades_collection — the pooled era's collections. Those are now
    effectively frozen: the admin UI that ever wrote to
    deposits_collection/withdrawals_collection was removed once the app
    went non-custodial, and trades_collection has been empty since the
    pool itself was retired (every pooled-era trade happened directly on
    the shared Swyftx account, never recorded here). A wallet with a live
    non-custodial key and real trade history correctly saw almost nothing
    in Activity as a result — confirmed live on 2026-10-25: the admin's
    own $13,260.17 withdrawal from mid-pooled-era was the ONLY row, while
    every deposit/withdrawal since (live-fetched or manually recorded via
    CashFlowAdminView) and every bot trade (in user_trades_collection) was
    invisible here. Fixed to read the SAME sources already powering the
    Leaderboard's wallet drill-down, the Community Overview, and the
    per-user activity endpoints: get_wallet_cash_flows() /
    get_community-wide wallet iteration for deposits/withdrawals, and
    user_trades_collection for buy/sell."""
    transactions: List[Dict] = []

    if is_admin_request:
        # Not filtered to status="active" — see get_live_leaderboard()'s
        # docstring for why. get_wallet_cash_flows() below handles each
        # wallet's own failure safely and self-heals a wrongly-"invalid"
        # key on its next successful fetch.
        active_wallets = {
            d.get("walletAddress")
            for d in user_exchange_keys_collection.find({"encryptedApiKey": {"$exists": True}}, {"walletAddress": 1})
        }
        manual_wallets = {
            d.get("walletAddress")
            for d in wallet_cash_flows_collection.find({}, {"walletAddress": 1})
        }
        for wallet in (active_wallets | manual_wallets):
            if not wallet:
                continue
            result = get_wallet_cash_flows(wallet)
            for f in result.get("flows", []):
                transactions.append({
                    "type": f["type"],
                    "amount": f["amountUsd"],
                    "currency": "USD",
                    "wallet": wallet,
                    "walletShort": _short_wallet(wallet),
                    "timestamp": f.get("timestamp"),
                    "isAdmin": wallet in ADMIN_WALLETS,
                })

        for t in user_trades_collection.find({}).sort("timestamp", -1).limit(500):
            wallet = t.get("walletAddress")
            transactions.append({
                "type": "buy" if t.get("side") == "buy" else "sell",
                "coin": t.get("coin", ""),
                "amount": t.get("quantity", 0),
                "price": t.get("price", 0),
                "timestamp": t["timestamp"].isoformat() if t.get("timestamp") else None,
                "wallet": wallet,
                "walletShort": _short_wallet(wallet),
                "swyftxId": t.get("orderId", ""),
                "isAdmin": wallet in ADMIN_WALLETS,
            })
        transactions.extend(_pool_activity({t.get("swyftxId") for t in transactions if t.get("swyftxId")}))

    else:
        if not wallet_address:
            return []

        result = get_wallet_cash_flows(wallet_address)
        for f in result.get("flows", []):
            transactions.append({
                "type": f["type"],
                "amount": f["amountUsd"],
                "currency": "USD",
                "timestamp": f.get("timestamp"),
            })

        for t in user_trades_collection.find({"walletAddress": wallet_address}).sort("timestamp", -1).limit(200):
            transactions.append({
                "type": "buy" if t.get("side") == "buy" else "sell",
                "coin": t.get("coin", ""),
                "amount": t.get("quantity", 0),
                "price": t.get("price", 0),
                "timestamp": t["timestamp"].isoformat() if t.get("timestamp") else None,
                "swyftxId": t.get("orderId", ""),
            })
        if wallet_address in ADMIN_WALLETS:
            transactions.extend(_pool_activity({t.get("swyftxId") for t in transactions if t.get("swyftxId")}))

    transactions.sort(key=lambda x: x.get("timestamp") or "", reverse=True)
    return transactions


# ── Persistent Trader State ──────────────────────────────────────────────────

DEFAULT_TRADER_STATE = {
    "pendingOrders": [],
    "autoTiers": {
        "tier1": {"deviation": 1, "allocation": 5},
        "tier2": {"deviation": 2, "allocation": 5},
        "tier3": {"deviation": 2, "allocation": 5},
    },
    "autoCooldowns": {},
    "autoTradeLog": [],
}


def get_trader_state() -> Dict:
    doc = trader_state_collection.find_one({"_id": "admin_state"})
    if not doc:
        return dict(DEFAULT_TRADER_STATE)
    doc.pop("_id", None)
    # Merge defaults for any missing keys
    for key, default_val in DEFAULT_TRADER_STATE.items():
        if key not in doc:
            doc[key] = default_val
    # Ensure all tier defaults are present
    if "autoTiers" in doc and isinstance(doc["autoTiers"], dict):
        for tier_key, tier_defaults in DEFAULT_TRADER_STATE["autoTiers"].items():
            if tier_key not in doc["autoTiers"]:
                doc["autoTiers"][tier_key] = dict(tier_defaults)
            elif isinstance(doc["autoTiers"][tier_key], dict):
                for k, v in tier_defaults.items():
                    doc["autoTiers"][tier_key].setdefault(k, v)
    return doc


def save_trader_state(state: Dict) -> Dict:
    # Deep-merge autoTiers so partial tier updates don't wipe other tiers
    if "autoTiers" in state:
        existing = trader_state_collection.find_one({"_id": "admin_state"})
        if existing and "autoTiers" in existing:
            merged = dict(existing["autoTiers"])
            for tier_key, tier_val in state["autoTiers"].items():
                if tier_key in merged and isinstance(tier_val, dict):
                    merged[tier_key] = {**merged[tier_key], **tier_val}
                else:
                    merged[tier_key] = tier_val
            state["autoTiers"] = merged

    # Guard autoActive.targets: the cron is the sole authority for real
    # buy/sell targets and always stamps every entry it writes with
    # "setAt" (api/auto-trade-cron.py). The browser's AutoTrader class only
    # ever keeps an optimistic *display* copy with no "setAt" at all. A
    # plain $set here would let any browser-triggered save (closing the
    # Trade tab, Start/Stop tier, Override Cooldowns) wholesale-replace the
    # cron's real targets with that setAt-less copy — every target then
    # looks "stale" on the cron's very next cycle and gets regenerated
    # anchored to the price AT THAT MOMENT, so it can never actually be
    # crossed and no trade ever fires, even though the UI still shows the
    # (just-destroyed) target as hit. Merge instead: only let an incoming
    # entry replace an existing one when it carries its own valid "setAt"
    # (i.e. it actually came from the cron).
    if "autoActive" in state and isinstance(state["autoActive"], dict):
        existing = trader_state_collection.find_one({"_id": "admin_state"})
        existing_active = existing.get("autoActive") if existing else None
        # The bot's own bookkeeping lives inside autoActive too. A browser save only sends isActive/tierActive, and the plain
        # $set below would DROP these markers; the next cron run then thought the profit plan had never been applied and
        # multiplied every sell level again, run after run (BTC T3 reached $123 million). Carry them forward.
        if isinstance(existing_active, dict):
            for _k in ("planVersion", "planArms"):
                if _k in existing_active and _k not in state["autoActive"]:
                    state["autoActive"][_k] = existing_active[_k]
        existing_targets = (
            existing_active.get("targets", {})
            if isinstance(existing_active, dict)
            else {}
        ) or {}

        incoming_targets = state["autoActive"].get("targets")
        if incoming_targets is None:
            # Caller isn't touching targets at all — carry the existing
            # ones forward so this $set doesn't silently drop them.
            state["autoActive"]["targets"] = existing_targets
        elif isinstance(incoming_targets, dict):
            merged_targets = dict(existing_targets)
            for key, val in incoming_targets.items():
                has_set_at = isinstance(val, dict) and isinstance(val.get("setAt"), (int, float))
                if not has_set_at and key in existing_targets:
                    continue  # preserve the cron's authoritative entry
                merged_targets[key] = val
            state["autoActive"]["targets"] = merged_targets

    trader_state_collection.update_one(
        {"_id": "admin_state"},
        {"$set": state},
        upsert=True
    )
    return {"success": True}


# ── User Preferences (per-wallet) ──────────────────────────────────────────

def get_user_preferences(wallet_address: str) -> Dict:
    """Get user preferences by wallet address."""
    doc = user_preferences_collection.find_one({"walletAddress": wallet_address})
    if not doc:
        return {"walletAddress": wallet_address, "darkMode": True, "cart": []}
    doc.pop("_id", None)
    return doc


def save_user_preferences(wallet_address: str, updates: Dict) -> Dict:
    """Save user preferences (partial update). Allowed keys: darkMode, cart."""
    allowed_keys = {"darkMode", "cart"}
    filtered = {k: v for k, v in updates.items() if k in allowed_keys}
    if not filtered:
        return {"success": False, "error": "No valid preference keys provided"}

    filtered["updatedAt"] = datetime.utcnow().isoformat()
    user_preferences_collection.update_one(
        {"walletAddress": wallet_address},
        {"$set": filtered, "$setOnInsert": {"walletAddress": wallet_address, "createdAt": datetime.utcnow().isoformat()}},
        upsert=True
    )
    return {"success": True}


def get_topup_preview(wallet_address: str, usdc: float) -> Dict:
    """What the bot WOULD buy if this much USDC were added right now. Reads live state and prices; places no orders."""
    from topup_preview import simulate
    from trade_guards import is_permanently_buy_denied, is_rebuy_blocked
    from profit_plan import plan_for
    usdc = max(10.0, min(1_000_000.0, float(usdc)))
    state = get_trader_state()
    active = state.get("autoActive") if isinstance(state.get("autoActive"), dict) else {}
    tier_active = active.get("tierActive") or {}
    targets = dict(active.get("targets") or {})
    cooldowns = dict(state.get("autoCooldowns") or {})
    auto_tiers = state.get("autoTiers") or state.get("autoTierAssets") or {}
    now_ms = int(time.time() * 1000)

    def settings_for(t):
        cfg = auto_tiers.get(f"tier{t}", {}) if isinstance(auto_tiers, dict) else {}
        return {"deviation": float(cfg.get("deviation", 1.0 if t == 1 else 2.0)),
                "allocation": float(cfg.get("allocation", 5.0)),
                "cooldownHours": float(cfg.get("cooldownHours", 24)),
                "sellDeviation": plan_for(t, state.get("autoProfitPlan"))["arm"]}

    repair_pending = False
    try:
        from repair_unsaved_buys import REPAIR_ID, UNSAVED_BUYS, apply_repair
        done = state.get("autoRepairs") if isinstance(state.get("autoRepairs"), dict) else {}
        if UNSAVED_BUYS and REPAIR_ID not in done:
            targets, cooldowns, _a, _s = apply_repair(UNSAVED_BUYS, targets, cooldowns, settings_for, now_ms)
            repair_pending = True
    except ImportError:
        pass

    pairs = []
    for coin, tiers in (state.get("autoTierAssignments") or {}).items():
        if is_permanently_buy_denied(coin):
            continue
        for t in (tiers if isinstance(tiers, list) else []):
            try:
                t = int(t)
            except (TypeError, ValueError):
                continue
            if tier_active.get(str(t)) or tier_active.get(t):
                pairs.append((coin, t))
    coins = sorted({c for c, _ in pairs})
    prices = get_prices_for_coins(coins) if coins else {}
    skip = set(retired_coin_codes())
    skip |= {c for c, u in (state.get("autoPausedAssets") or {}).items() if isinstance(u, (int, float)) and u > now_ms}
    blocklist = state.get("autoRebuyBlocklist") or {}
    skip |= {c for c in coins if is_rebuy_blocked(blocklist, c, datetime.utcnow())}
    lim = get_daily_limit_info(wallet_address)
    single = float(os.getenv("MAX_SINGLE_TRADE_USDC", "250"))
    reserve = float(os.getenv("MIN_USDC_RESERVE", "30"))
    from buy_order import order_pairs, explain, underweight_buckets, shit_list, SHIT_LIST_MAX_BUY
    from coin_cap import recent_buys
    from buy_order import group_of as _group_of
    ranks = get_coin_ranks(refresh=True)
    pri = refresh_coin_priority()
    info = {"careful": pri.get("careful") or [], "focus": pri.get("focus") or []}
    try:
        held = _get_user_swyftx_client(wallet_address).get_holdings()
        held_prices = get_prices_for_coins(sorted(c for c in held if c not in ("USDC", "USDT", "USD", "AUD"))) if held else {}
        info["buckets"] = underweight_buckets(held, held_prices)
    except Exception as e:
        print(f"[preview] holdings unavailable, skipping the 'holds little' ordering: {e}")
    careful_set = shit_list(info["careful"])
    out = simulate(usdc, pairs, prices, targets, cooldowns, {t: settings_for(t) for t in (1, 2, 3)}, now_ms, skip,
                   spent24h=lim["spent24h"], daily_limit=lim["limit"], reserve=reserve, max_single=single,
                   order_fn=lambda p, pr, tg: order_pairs(p, pr, tg, ranks, info),
                   cap_fn=lambda c: SHIT_LIST_MAX_BUY if c in careful_set else None,
                   recent_by_coin=recent_buys(state.get("autoTradeLog") or [], now_ms), group_fn=lambda c: _group_of(c, ranks.get(c)))
    out["shitList"] = sorted({x["coin"] for x in out["rows"] + out["waiting"] if x["coin"] in careful_set})
    for r in out["rows"]:
        r["tags"] = explain(r["coin"], ranks, info)
        r["group"] = ", ".join(r["tags"])
    out["repairPending"] = repair_pending
    out["maxSingleBuy"] = single
    out["reserve"] = reserve
    out["pricesAt"] = datetime.utcnow().isoformat() + "Z"
    return out


def _bot_rules_safe() -> Dict:
    try:
        from daily_limit import bot_rules
        state = get_trader_state()
        return bot_rules(state.get("autoTiers") or state.get("autoTierAssets") or {})
    except Exception as e:
        print(f"[daily-limit] rules unavailable: {e}")
        return {}


def get_coin_priority() -> Dict:
    """Stored shit list ("Careful") and accumulate list (Dip Report focus). Never fetches, never raises."""
    try:
        doc = coin_sizing_collection.find_one({"_id": "priority"}) or {}
        return {"careful": list(doc.get("careful") or []), "focus": list(doc.get("focus") or []), "at": doc.get("at")}
    except Exception as e:
        print(f"[priority] unavailable: {e}")
        return {"careful": [], "focus": []}


def refresh_coin_priority(force: bool = False) -> Dict:
    """Rebuild the two lists from the Dip Report (cached 24h). The trading cron only READS them; this runs after a trading
    run when they are stale, and when the admin opens the preview."""
    cur = get_coin_priority()
    at = cur.get("at")
    if not force and at and (datetime.utcnow() - at) < timedelta(hours=24):
        return cur
    try:
        coins = get_dip_report().get("coins", [])
        careful = sorted(c["coin"] for c in coins if str(c.get("advice", "")).startswith("Careful"))
        focus = sorted(c["coin"] for c in coins if c.get("focus"))
        if coins:
            coin_sizing_collection.replace_one({"_id": "priority"}, {"_id": "priority", "at": datetime.utcnow(), "careful": careful, "focus": focus}, upsert=True)
            return {"careful": careful, "focus": focus, "at": datetime.utcnow()}
    except Exception as e:
        print(f"[priority] refresh failed: {e}")
    return cur


def get_coin_ranks(refresh: bool = False) -> Dict[str, int]:
    """CoinGecko market-cap rank per coin (1 = biggest), from the stored list the Holdings groups also use. Never raises.
    refresh=True may fetch (cached 20h); the trading cron passes False so it never waits on the network."""
    try:
        coins = refresh_coin_classes() if refresh else (coin_sizing_collection.find_one({"_id": "classes"}) or {}).get("coins", {})
        return {c: v["rank"] for c, v in (coins or {}).items() if isinstance(v, dict) and isinstance(v.get("rank"), int)}
    except Exception as e:
        print(f"[ranks] unavailable: {e}")
        return {}


def get_withdraw_plan(wallet_address: str, amount: float, currency: str, prefer_losses: bool = False, exclude=None) -> Dict:
    """What to use / sell to take `amount` out of this wallet's own Swyftx account. PLAN ONLY: nothing is sold or moved."""
    from withdraw_plan import plan_withdrawal, CASH_CODES
    client = _get_user_swyftx_client(wallet_address)
    try:
        holdings = client.get_holdings()
    except SwyftxAuthError as e:
        raise ValueError(f"Could not read your Swyftx balance: {e}")
    codes = [c for c, q in holdings.items() if c not in CASH_CODES and q and q > 0]
    prices = get_prices_for_coins(codes) if codes else {}
    avg: Dict[str, float] = {}
    try:
        if is_admin(wallet_address):
            for c in (get_coin_stats().get("coins") or []):
                a = float(c.get("avgCost") or 0)
                if c.get("coin") and a > 0:
                    avg[c["coin"]] = a
        else:
            for c in codes:
                a = get_user_avg_cost(wallet_address, c)
                if a > 0:
                    avg[c] = a
    except Exception as e:
        print(f"[withdraw] average costs unavailable, profit/loss will be blank: {e}")
    pri = get_coin_priority()
    out = plan_withdrawal(amount, currency, holdings, prices, avg, get_coin_ranks(), pri.get("careful") or [], pri.get("focus") or [],
                          get_aud_to_usd_rate(), prefer_losses=prefer_losses, exclude=exclude or [])
    out["pricesAt"] = datetime.utcnow().isoformat() + "Z"
    return out


def get_daily_limit_info(wallet_address: str) -> Dict:
    """This wallet's daily buying limit (its own, or the default) and how much it has bought in the last 24 hours."""
    from daily_limit import effective_limit, DEFAULT_LIMIT, CEILING, MINIMUM
    doc = user_preferences_collection.find_one({"walletAddress": wallet_address}) or {}
    spent = 0.0
    try:
        log = (get_trader_state().get("autoTradeLog") if is_admin(wallet_address)
               else get_user_trader_state(wallet_address).get("tradeLog")) or []
        cutoff = datetime.utcnow() - timedelta(hours=24)
        for e in log:
            if str(e.get("side", "")).lower() != "buy":
                continue
            try:
                t = datetime.fromisoformat(str(e.get("timestamp") or e.get("time") or "").replace("Z", "+00:00")).replace(tzinfo=None)
            except (ValueError, TypeError):
                continue
            if t > cutoff:
                spent += float(e.get("qty", e.get("quantity", 0)) or 0) * float(e.get("price", 0) or 0)
    except Exception as ex:
        print(f"[daily-limit] spend lookup failed: {ex}")
    return {"limit": effective_limit(doc.get("dailyBuyLimitUsdc")), "isCustom": doc.get("dailyBuyLimitUsdc") is not None,
            "default": min(CEILING, DEFAULT_LIMIT), "min": MINIMUM, "max": CEILING, "spent24h": round(spent, 2),
            "rules": _bot_rules_safe()}


def set_daily_limit(wallet_address: str, value, requester_wallet: str = None) -> Dict:
    """A wallet sets its OWN daily buying limit (clamped to the allowed range)."""
    from daily_limit import clean_limit
    if requester_wallet and requester_wallet != wallet_address:
        raise ValueError("You can only change your own daily limit")
    v = clean_limit(value)
    if v is None:
        raise ValueError("Enter a number")
    user_preferences_collection.update_one(
        {"walletAddress": wallet_address},
        {"$set": {"dailyBuyLimitUsdc": v, "updatedAt": datetime.utcnow().isoformat()},
         "$setOnInsert": {"walletAddress": wallet_address, "createdAt": datetime.utcnow().isoformat()}},
        upsert=True)
    return get_daily_limit_info(wallet_address)


def get_daily_limits_for(wallets: List[str]) -> Dict[str, float]:
    """Saved limits for a batch of wallets (only wallets that set one)."""
    out = {}
    for d in user_preferences_collection.find({"walletAddress": {"$in": list(wallets)}, "dailyBuyLimitUsdc": {"$exists": True}}):
        out[d["walletAddress"]] = d["dailyBuyLimitUsdc"]
    return out


def sync_deposits_from_client(wallet_address: str, deposits: List[Dict], total_pool_value: float) -> Dict:
    user = users_collection.find_one({"walletAddress": wallet_address})
    if not user:
        register_user(wallet_address)
        user = users_collection.find_one({"walletAddress": wallet_address})

    pool = get_pool_state()
    if pool["totalShares"] <= 0 and total_pool_value > 0:
        initialize_pool(total_pool_value)
        pool = get_pool_state()

    imported = 0
    skipped = 0
    total_new_shares = 0.0
    total_new_deposited = 0.0

    for dep in deposits:
        tx_hash = dep.get("txHash", "")
        amount = dep.get("amount", 0)
        if not tx_hash or amount <= 0:
            skipped += 1
            continue

        existing = deposits_collection.find_one({"txHash": tx_hash})
        if existing:
            skipped += 1
            continue

        nav = dep.get("nav", 1.0)
        shares = dep.get("shares", 0)
        if shares <= 0:
            shares = amount / nav if nav > 0 else amount

        deposit_doc = {
            "userId": wallet_address,
            "amount": amount,
            "currency": dep.get("currency", "USDC"),
            "txHash": tx_hash,
            "shares": shares,
            "nav": nav,
            "timestamp": datetime.utcnow(),
            "status": "completed",
            "source": "client_sync"
        }

        try:
            deposits_collection.insert_one(deposit_doc)
            total_new_shares += shares
            total_new_deposited += amount
            imported += 1
        except DuplicateKeyError:
            skipped += 1

    if total_new_shares > 0 or total_new_deposited > 0:
        users_collection.update_one(
            {"walletAddress": wallet_address},
            {"$inc": {
                "shares": total_new_shares,
                "totalDeposited": total_new_deposited
            }}
        )

        pool_state_collection.update_one(
            {"_id": "pool"},
            {"$inc": {"totalShares": total_new_shares}}
        )

        _recalculate_allocations()

    return {
        "success": True,
        "imported": imported,
        "skipped": skipped,
        "newShares": total_new_shares,
        "newDeposited": total_new_deposited
    }


def get_db_debug() -> Dict:
    try:
        db.command("ping")
        connected = True
    except Exception as e:
        connected = False
        return {"connected": False, "error": str(e)}

    counts = {
        "users": users_collection.count_documents({}),
        "deposits": deposits_collection.count_documents({}),
        "trades": trades_collection.count_documents({}),
        "withdrawals": withdrawals_collection.count_documents({}),
        "pool_state": pool_state_collection.count_documents({}),
        "trader_state": trader_state_collection.count_documents({})
    }

    pool_doc = pool_state_collection.find_one({"_id": "pool"})
    pool_info = {
        "totalShares": pool_doc.get("totalShares", 0) if pool_doc else None,
        "initialized": pool_doc.get("initialized").isoformat() if pool_doc and pool_doc.get("initialized") else None,
        "exists": pool_doc is not None
    }

    sample_users = []
    for u in users_collection.find().limit(10):
        w = u.get("walletAddress", "")
        sample_users.append({
            "wallet": w[:6] + "..." + w[-4:] if len(w) > 10 else w,
            "shares": u.get("shares", 0),
            "totalDeposited": u.get("totalDeposited", 0),
            "allocation": u.get("allocation", 0),
        })

    return {
        "connected": connected,
        "database": DB_NAME,
        "collections": db.list_collection_names(),
        "counts": counts,
        "poolState": pool_info,
        "adminConfig": {
            "count": len(ADMIN_WALLETS),
            "wallets": [w[:6] + "..." + w[-4:] if len(w) > 10 else w for w in ADMIN_WALLETS]
        },
        "sampleUsers": sample_users
    }


def admin_import_user(wallet_address: str, deposit_amount: float,
                       total_pool_value: float, tx_hash: str = None) -> Dict:
    existing = users_collection.find_one({"walletAddress": wallet_address})
    if not existing:
        register_user(wallet_address)

    if not tx_hash:
        tx_hash = f"admin_import_{wallet_address[:8]}_{int(datetime.utcnow().timestamp())}"

    existing_dep = deposits_collection.find_one({"txHash": tx_hash})
    if existing_dep:
        return {
            "success": False,
            "error": "Deposit with this txHash already exists",
            "existingAmount": existing_dep.get("amount", 0)
        }

    try:
        result = record_deposit(
            wallet_address, deposit_amount, tx_hash,
            total_pool_value, "USDC"
        )
        return {
            "success": True,
            "wallet": wallet_address,
            "walletShort": wallet_address[:4] + "..." + wallet_address[-4:],
            "amount": deposit_amount,
            "shares": result.get("shares", 0),
            "nav": result.get("nav", 0),
            "txHash": tx_hash
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


def sync_trades_from_swyftx(trades: List[Dict]) -> Dict:
    allocations = calculate_pool_allocations()

    imported = 0
    skipped = 0

    for t in trades:
        swyftx_id = t.get("swyftxId", "")
        if not swyftx_id:
            skipped += 1
            continue

        existing = trades_collection.find_one({"swyftxId": swyftx_id})
        if existing:
            skipped += 1
            continue

        coin = t.get("coin", "")
        trade_type = t.get("type", "buy")
        quantity = float(t.get("quantity", 0))
        trigger = float(t.get("trigger", 0))
        amount = float(t.get("amount", quantity))
        timestamp_str = t.get("timestamp", "")
        price = trigger if trigger > 0 else float(t.get("price", 0))

        if not coin or amount <= 0:
            skipped += 1
            continue

        try:
            if timestamp_str:
                ts = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
            else:
                ts = datetime.utcnow()
        except (ValueError, TypeError):
            ts = datetime.utcnow()

        # Swyftx BUY: quantity = AUD spent; SELL: quantity = crypto sold
        # Store 'amount' as AUD value for consistency
        if trade_type == "buy":
            aud_amount = quantity  # quantity IS the AUD amount for buys
        else:
            aud_amount = quantity * price if price > 0 else amount

        trade_doc = {
            "coin": coin,
            "type": trade_type,
            "amount": aud_amount,
            "price": price,
            "timestamp": ts,
            "swyftxId": swyftx_id,
            "userAllocations": allocations,
            "source": "swyftx_sync"
        }

        try:
            trades_collection.insert_one(trade_doc)
            imported += 1
        except DuplicateKeyError:
            skipped += 1

    return {
        "success": True,
        "imported": imported,
        "skipped": skipped
    }


def calculate_pool_allocations() -> Dict[str, float]:
    pool = get_pool_state()
    total_shares = pool["totalShares"]

    if total_shares <= 0:
        return {}

    users = list(users_collection.find({
        "isActive": True, "shares": {"$gt": 0},
        "walletAddress": {"$nin": ADMIN_WALLETS}
    }))

    if not users:
        return {}

    allocations = {}
    for user in users:
        user_shares = user.get("shares", 0.0)
        allocation_pct = (user_shares / total_shares) * 100.0
        allocations[user["walletAddress"]] = allocation_pct

        users_collection.update_one(
            {"walletAddress": user["walletAddress"]},
            {"$set": {"allocation": allocation_pct}}
        )

    return allocations


# ── Non-custodial trading: per-user Swyftx API keys ─────────────────────────
# Oct 2026 architecture pivot — BUDJU never holds or pools user funds. Each
# user supplies their OWN Swyftx API key (trade-only permissions; withdraw
# disabled on their end) and the bot trades directly in their account. This
# section replaces the deposit/share/NAV flow for any wallet that sets one up.
#
# The existing pooled accounting (users.shares, pool_state, deposits,
# withdrawals) is untouched and keeps serving existing pool members until
# they're paid out — the two models coexist during the transition.

from crypto_utils import encrypt_secret, decrypt_secret, mask_secret, reencrypt_token
from swyftx_client import SwyftxClient, SwyftxAuthError
from asset_registry import ASSET_CG_IDS
from urllib.request import urlopen, Request
from concurrent.futures import ThreadPoolExecutor, as_completed

# Every connected wallet's own Swyftx account used to be read in a plain
# `for doc in docs:` loop in get_live_leaderboard(), get_community_
# aggregate_holdings(), and get_community_cash_flows() — each wallet's
# fetch (token refresh + balance call, or two separate deposit/withdrawal
# history calls) is a blocking network round trip to Swyftx, so N wallets
# meant N round trips back-to-back. Confirmed live on 2026-10-26: the
# Trade page's "Loading trading data..." screen and the Leaderboard both
# felt sluggish with just 4 connected wallets, because THREE separate
# endpoints each ran their own full sequential loop over those same 4
# wallets on every page load. These are I/O-bound (waiting on Swyftx's
# servers, not CPU), so Python threads parallelize them for real despite
# the GIL — pymongo's MongoClient and the module-level token/asset-map
# caches above are safe to hit from multiple threads at once.
_WALLET_FETCH_MAX_WORKERS = 8


def _fetch_wallets_in_parallel(items: list, worker) -> list:
    """Runs `worker(item)` for every item in `items` concurrently, returning
    `[(item, result, error), ...]` in the SAME order as `items` (result is
    None on error, error is None on success) — callers can loop over this
    exactly like the sequential `for item in items: try: ... except ...`
    blocks it replaces. A single item's exception is captured per-item, not
    raised, so one wallet's Swyftx error can never abort every other
    wallet's fetch."""
    if not items:
        return []
    results: list = [None] * len(items)
    with ThreadPoolExecutor(max_workers=min(_WALLET_FETCH_MAX_WORKERS, len(items))) as pool:
        future_to_index = {pool.submit(worker, item): i for i, item in enumerate(items)}
        for future in as_completed(future_to_index):
            i = future_to_index[future]
            try:
                results[i] = (items[i], future.result(), None)
            except Exception as e:
                results[i] = (items[i], None, e)
    return results


def _fetch_one_wallet_holdings(doc: Dict) -> Dict:
    """Shared worker for get_live_leaderboard() and
    get_community_aggregate_holdings() — both just want {code: amount}
    for one wallet's own Swyftx account."""
    api_key = decrypt_secret(doc["encryptedApiKey"])
    client = SwyftxClient(api_key)
    return client.get_holdings()


def get_budju_token_balance(wallet_address: str) -> float:
    """On-chain BUDJU balance for a wallet, via the same RPC path as deposit
    verification. The client-side check in WalletConnect/Balance.tsx is
    UI-only (a wallet could lie about passing it) — this is the real gate
    that must be checked again server-side before accepting an API key."""
    try:
        resp = _solana_rpc(
            "getTokenAccountsByOwner",
            [wallet_address, {"mint": BUDJU_MINT}, {"encoding": "jsonParsed", "commitment": "confirmed"}],
        )
    except Exception:
        raise ValueError("Could not reach Solana to verify your BUDJU balance. Please try again shortly.")

    result = resp.get("result", {})
    accounts = result.get("value", []) if isinstance(result, dict) else []
    total = 0.0
    for acct in accounts:
        info = acct.get("account", {}).get("data", {}).get("parsed", {}).get("info", {})
        ui_amount = (info.get("tokenAmount", {}) or {}).get("uiAmount")
        if ui_amount:
            total += float(ui_amount)
    return total


def check_budju_gate(wallet_address: str) -> Tuple[bool, float]:
    """Returns (passes_gate, current_budju_balance)."""
    balance = get_budju_token_balance(wallet_address)
    return balance >= BUDJU_GATE_REQUIRED, balance


def save_user_swyftx_key(wallet_address: str, api_key: str) -> Dict:
    """Validate the BUDJU gate, test-connect the supplied key against Swyftx,
    then store it encrypted. Never stores (or returns) the key if either
    check fails — a key that doesn't even authenticate is worse than no key,
    since the trading loop would otherwise waste cycles on a dead account."""
    if not wallet_address:
        raise ValueError("wallet_address is required")
    if not api_key or len(api_key.strip()) < 10:
        raise ValueError("That doesn't look like a valid Swyftx API key")
    api_key = api_key.strip()

    passes_gate, balance = check_budju_gate(wallet_address)
    if not passes_gate:
        raise ValueError(
            f"This wallet holds {balance:,.0f} BUDJU — the bot requires "
            f"{BUDJU_GATE_REQUIRED:,.0f} BUDJU to connect a trading key."
        )

    client = SwyftxClient(api_key)
    ok, auth_error = client.test_connection()
    if not ok:
        raise ValueError(f"Swyftx rejected this API key: {auth_error}")

    encrypted = encrypt_secret(api_key)
    now = datetime.utcnow()
    user_exchange_keys_collection.update_one(
        {"walletAddress": wallet_address},
        {"$set": {
            "walletAddress": wallet_address,
            "exchange": "swyftx",
            "encryptedApiKey": encrypted,
            "maskedApiKey": mask_secret(api_key),
            "status": "active",
            "lastValidatedAt": now,
            "lastError": None,
            "updatedAt": now,
        }, "$setOnInsert": {"addedAt": now}},
        upsert=True,
    )
    _drop_leaderboard_snapshot()           # the old snapshot may list this wallet as unreachable
    return {"success": True, "status": "active", "maskedApiKey": mask_secret(api_key)}


def _drop_leaderboard_snapshot() -> None:
    try:
        leaderboard_cache_collection.delete_one({"_id": "latest"})
    except Exception as e:
        print(f"[leaderboard] could not clear snapshot: {e}")


def key_encryption_status(run: bool = False) -> Dict:
    """How many saved Swyftx keys are protected by the current secret, by the previous one, or can't be read at all.
    With run=True, every key still on the previous secret is re-encrypted under the current one. Never returns a key."""
    out = {"onCurrent": 0, "onPrevious": 0, "unreadable": 0, "migratedNow": 0}
    for doc in user_exchange_keys_collection.find({"encryptedApiKey": {"$exists": True}}):
        new_token, status = reencrypt_token(doc["encryptedApiKey"])
        if status == "current":
            out["onCurrent"] += 1
        elif status == "failed":
            out["unreadable"] += 1
        elif run:
            user_exchange_keys_collection.update_one({"_id": doc["_id"]}, {"$set": {"encryptedApiKey": new_token}})
            out["migratedNow"] += 1
            out["onCurrent"] += 1
        else:
            out["onPrevious"] += 1
    out["previousSecretSet"] = bool(os.getenv("SWYFTX_KEY_ENCRYPTION_SECRET_PREVIOUS"))
    out["ran"] = bool(run)
    return out


def get_user_swyftx_key_status(wallet_address: str) -> Dict:
    """Status only — never returns the key itself, encrypted or otherwise."""
    doc = user_exchange_keys_collection.find_one({"walletAddress": wallet_address})
    if not doc:
        return {"configured": False}
    return {
        "configured": True,
        "exchange": doc.get("exchange", "swyftx"),
        "status": doc.get("status", "unknown"),
        "maskedApiKey": doc.get("maskedApiKey"),
        "addedAt": doc.get("addedAt").isoformat() if doc.get("addedAt") else None,
        "lastValidatedAt": doc.get("lastValidatedAt").isoformat() if doc.get("lastValidatedAt") else None,
        "lastError": doc.get("lastError"),
    }


def remove_user_swyftx_key(wallet_address: str) -> Dict:
    result = user_exchange_keys_collection.delete_one({"walletAddress": wallet_address})
    return {"success": True, "removed": result.deleted_count > 0}


def link_admin_master_key(wallet_address: str) -> Dict:
    """Admin-only convenience: the admin's Swyftx key is already configured
    server-side as SWYFTX_API_KEY (it's what powers the legacy pooled bot)
    — this reuses that exact key for the admin's own entry in the per-user
    system instead of asking them to paste it again into the UI. Only ever
    links to a wallet that's already an admin; never usable for anyone
    else's wallet, and never returns or logs the key itself."""
    if not is_admin(wallet_address):
        raise ValueError("Admin access required")

    master_key = os.getenv("SWYFTX_API_KEY", "")
    if not master_key:
        raise ValueError("SWYFTX_API_KEY is not configured on the server")

    client = SwyftxClient(master_key)
    ok, auth_error = client.test_connection()
    if not ok:
        raise ValueError(f"The server's master Swyftx key failed to authenticate: {auth_error}")

    now = datetime.utcnow()
    user_exchange_keys_collection.update_one(
        {"walletAddress": wallet_address},
        {"$set": {
            "walletAddress": wallet_address,
            "exchange": "swyftx",
            "encryptedApiKey": encrypt_secret(master_key),
            "maskedApiKey": mask_secret(master_key),
            "status": "active",
            "lastValidatedAt": now,
            "lastError": None,
            "updatedAt": now,
        }, "$setOnInsert": {"addedAt": now}},
        upsert=True,
    )
    _drop_leaderboard_snapshot()
    return {"success": True, "status": "active", "maskedApiKey": mask_secret(master_key)}


def _get_user_swyftx_client(wallet_address: str) -> SwyftxClient:
    """Internal only — decrypts a user's key and returns a scoped client.
    Never call this from a request handler that echoes the result back
    verbatim; only the derived data (balances, trade results) may leave
    this process, never the key or client object."""
    doc = user_exchange_keys_collection.find_one({"walletAddress": wallet_address})
    if not doc or not doc.get("encryptedApiKey"):
        raise ValueError("No Swyftx API key on file for this wallet")
    api_key = decrypt_secret(doc["encryptedApiKey"])
    return SwyftxClient(api_key)


def _is_transient_swyftx_error(err: Exception) -> bool:
    """Only a genuine 401/403 reliably proves a key itself is bad (revoked,
    wrong scope, or never worked). Everything else — 429 (rate limited),
    5xx, 400 (a request-shape problem on OUR side), timeouts, or any other
    transport failure — must NOT flip status away from "active": doing so
    silently drops the wallet out of every `find({"status": "active"})`
    query (leaderboard, aggregate holdings, Activity, ...) until someone
    notices and manually re-links it.

    Confirmed live TWICE: on 2026-10-24, a single 429 right after linking
    the admin's master key marked it "invalid" and the leaderboard
    immediately stopped even attempting that wallet. On 2026-10-25, the
    deposit/withdrawal history endpoint's sortby=date param (since removed
    — see swyftx_client.py) got rejected with a 400 on literally every
    call, which this function originally treated as non-transient — so
    EVERY connected wallet's key got marked "invalid" within minutes,
    even though not a single one was actually bad. The old allowlist
    approach (name only 429/5xx as safe) kept getting the policy backwards
    whenever a NEW kind of non-credential failure showed up; a denylist of
    just 401/403 is the only version of this that can't repeat that."""
    msg = str(err)
    return "HTTP 401" not in msg and "HTTP 403" not in msg


def _mark_key_valid(wallet_address: str) -> None:
    """Self-heal: a successful live call proves this wallet's key works
    right now, so always reset status -> "active" and clear lastError,
    regardless of what status was before. This is what lets a wallet that
    got wrongly marked "invalid" by a past bug (e.g. the 2026-10-25 sortby
    400 misclassification) recover automatically on its very next
    successful fetch, with no manual DB fix or admin action required."""
    user_exchange_keys_collection.update_one(
        {"walletAddress": wallet_address},
        {"$set": {"status": "active", "lastValidatedAt": datetime.utcnow(), "lastError": None}},
    )


def get_user_personal_holdings(wallet_address: str) -> Dict:
    """Live coin holdings for one user, fetched from THEIR OWN Swyftx
    account via their own key — not from the pooled share ledger."""
    client = _get_user_swyftx_client(wallet_address)
    try:
        holdings = client.get_holdings()
    except SwyftxAuthError as e:
        update = {"lastError": str(e)}
        if not _is_transient_swyftx_error(e):
            update["status"] = "invalid"
        user_exchange_keys_collection.update_one({"walletAddress": wallet_address}, {"$set": update})
        raise ValueError(f"Could not fetch your Swyftx balance: {e}")
    _mark_key_valid(wallet_address)
    return {"walletAddress": wallet_address, "holdings": holdings}


def get_user_live_position(wallet_address: str) -> Dict:
    """Live cumulative cash + crypto balance for one user, read straight
    from THEIR OWN Swyftx account via their own key. This replaces the old
    pooled shares/NAV "position" entirely — no allocation%, no shares, no
    stale pool math. Mirrors the cash/crypto split get_live_leaderboard()
    computes for every wallet, but for just this one."""
    client = _get_user_swyftx_client(wallet_address)
    try:
        holdings = client.get_holdings()
    except SwyftxAuthError as e:
        update = {"lastError": str(e)}
        if not _is_transient_swyftx_error(e):
            update["status"] = "invalid"
        user_exchange_keys_collection.update_one({"walletAddress": wallet_address}, {"$set": update})
        raise ValueError(f"Could not fetch your Swyftx balance: {e}")
    _mark_key_valid(wallet_address)

    crypto_codes = [c for c in holdings.keys() if c not in ("USDC", "USD", "AUD", "USDT")]
    prices = get_prices_for_coins(crypto_codes)
    aud_to_usd = get_aud_to_usd_rate()

    cash_value = 0.0
    crypto_value = 0.0
    # Raw per-currency amounts, in that currency's OWN units — not
    # converted/blended. The combined cash_value above is useful for a
    # single total, but a wallet holding AUD + USDC must be able to see
    # each currency separately rather than one number mislabeled "USDC".
    cash_by_currency = {"AUD": 0.0, "USD": 0.0, "USDC": 0.0, "USDT": 0.0}
    for code, amount in holdings.items():
        if code == "AUD":
            # AUD is worth less than 1 USD — must convert, not count 1:1.
            cash_value += amount * aud_to_usd
            cash_by_currency["AUD"] += amount
        elif code in ("USDC", "USD", "USDT"):
            cash_value += amount
            cash_by_currency[code] += amount
        else:
            crypto_value += amount * prices.get(code, 0.0)

    total_value = cash_value + crypto_value
    return {
        "walletAddress": wallet_address,
        "cashValue": round(cash_value, 2),
        "cryptoValue": round(crypto_value, 2),
        "totalValue": round(total_value, 2),
        "pctCash": round((cash_value / total_value * 100), 1) if total_value > 0 else 0,
        "pctCrypto": round((crypto_value / total_value * 100), 1) if total_value > 0 else 0,
        "cashByCurrency": {k: round(v, 2) for k, v in cash_by_currency.items()},
    }


def get_user_priced_holdings(wallet_address: str) -> Dict:
    """This wallet's own per-coin holdings, each priced in USD via their
    own account. get_user_live_position() above only returns the
    cash/crypto *totals* — the Trade page's "Mine" Holdings grid needs
    each coin kept separate so it can show a wallet's actual coins (e.g.
    FLR, ARB, CC — whatever Swyftx lists, not just BUDJU's ~30-coin
    registry) instead of a slice of the pooled master account."""
    client = _get_user_swyftx_client(wallet_address)
    try:
        holdings = client.get_holdings()
    except SwyftxAuthError as e:
        update = {"lastError": str(e)}
        if not _is_transient_swyftx_error(e):
            update["status"] = "invalid"
        user_exchange_keys_collection.update_one({"walletAddress": wallet_address}, {"$set": update})
        raise ValueError(f"Could not fetch your Swyftx balance: {e}")
    _mark_key_valid(wallet_address)

    crypto_codes = [
        c for c, amount in holdings.items()
        if c not in ("USDC", "USD", "AUD", "USDT") and amount > 0
    ]
    prices = get_prices_for_coins(crypto_codes)
    changes = get_price_changes_for_coins(crypto_codes)

    assets = []
    for code in crypto_codes:
        balance = holdings[code]
        price = prices.get(code, 0.0)
        assets.append({
            "code": code,
            "balance": balance,
            "priceUsd": price,
            "usdValue": round(balance * price, 2),
            "change24h": round(changes.get(code, 0.0), 2),
        })
    assets.sort(key=lambda a: a["usdValue"], reverse=True)
    return {"walletAddress": wallet_address, "assets": assets}


def get_community_aggregate_holdings() -> Dict:
    """Admin view: iterate every wallet with a key on file and fetch its
    holdings via that wallet's OWN credentials, then sum into a per-coin
    community total. This is the "cumulative total" view the non-custodial
    model replaces the pooled NAV/leaderboard with — it's a live read
    across everyone's own accounts, not a shared ledger BUDJU controls.
    One wallet's key failing (revoked, invalid) is logged and skipped —
    never allowed to crash the whole aggregate.

    Does not pre-filter by status="active" for the same self-healing
    reason as get_live_leaderboard() above — see that docstring."""
    docs = list(user_exchange_keys_collection.find({"encryptedApiKey": {"$exists": True}}))
    per_wallet = []
    totals: Dict[str, float] = {}
    errors = 0

    for doc, holdings, err in _fetch_wallets_in_parallel(docs, _fetch_one_wallet_holdings):
        wallet = doc.get("walletAddress")
        if err is None:
            per_wallet.append({"walletAddress": wallet, "holdings": holdings})
            for coin, amount in holdings.items():
                totals[coin] = totals.get(coin, 0.0) + amount
            _mark_key_valid(wallet)
        elif isinstance(err, SwyftxAuthError):
            errors += 1
            update = {"lastError": str(err)}
            if not _is_transient_swyftx_error(err):
                update["status"] = "invalid"
            user_exchange_keys_collection.update_one({"walletAddress": wallet}, {"$set": update})
        else:
            errors += 1

    return {
        "walletCount": len(docs),
        "activeWallets": len(per_wallet),
        "erroredWallets": errors,
        "totals": totals,
        "perWallet": per_wallet,
    }


# ── Phase 2: per-user auto-trading ──────────────────────────────────────────
# There is only ONE bot — one brain, one set of tier settings, one coin
# list, one on/off switch — the SAME "Auto Trade" screen the admin edits
# (trader_state_collection, see get_trader_state()/DEFAULT_TRADER_STATE
# above). The single unified cron (api/auto-trade-cron.py) reads that
# shared rulebook and carries it out inside every connected wallet's own
# Swyftx account — including the admin's — with that wallet's own key,
# sized from that wallet's own USDC balance.
#
# Only this per-wallet document remains: each account's own computed price
# targets, cooldown timers, and trade history. Those aren't decisions —
# they're just where that particular account's own ratchet currently sits,
# which naturally differs wallet to wallet based on when each one actually
# traded (same as the pooled bot's own single-account state always has).
# Before 2026-10-25 this document also held its own copy of autoTiers/
# tierActive/tierAssignments, defaulting every coin in the registry to all
# three tiers — that let coins get auto-enrolled and traded without ever
# being added to T1/T2/T3 on the admin's screen (concrete LUMIA incident).
# Removed.

DEFAULT_USER_TRADER_STATE = {
    "targets": {},
    "cooldowns": {},
}


def get_user_trader_state(wallet_address: str) -> Dict:
    """Per-wallet computed targets/cooldowns/trade history only — tier
    settings, coin assignments, and on/off state all come from the shared
    get_trader_state() (the admin's "Auto Trade" screen) instead."""
    doc = user_trader_state_collection.find_one({"walletAddress": wallet_address})
    if not doc:
        return {"walletAddress": wallet_address, **json.loads(json.dumps(DEFAULT_USER_TRADER_STATE))}
    doc.pop("_id", None)
    for key, default_val in DEFAULT_USER_TRADER_STATE.items():
        if key not in doc:
            doc[key] = default_val
    return doc


def save_user_trader_state(wallet_address: str, state: Dict) -> Dict:
    state = dict(state)
    state["walletAddress"] = wallet_address
    state["updatedAt"] = datetime.utcnow()
    user_trader_state_collection.update_one(
        {"walletAddress": wallet_address},
        {"$set": state},
        upsert=True,
    )
    return {"success": True}


def get_user_auto_trade_status(wallet_address: str) -> Dict:
    """Whether this wallet's own bot is turned on. Connecting a key alone
    never enables trading — that's a separate, explicit opt-in."""
    doc = user_exchange_keys_collection.find_one({"walletAddress": wallet_address})
    if not doc:
        return {"configured": False, "autoTradeEnabled": False}
    return {
        "configured": True,
        "status": doc.get("status"),
        "autoTradeEnabled": bool(doc.get("autoTradeEnabled", False)),
        "autoTradeEnabledAt": doc.get("autoTradeEnabledAt"),
    }


def set_user_auto_trade_enabled(wallet_address: str, enabled: bool, requester_wallet: str = None) -> Dict:
    """Opt-in/opt-out for one wallet's trading bot. A wallet can toggle its
    own bot; an admin can toggle ANY wallet's bot from the admin's own
    session (e.g. the Leaderboard's per-wallet admin controls), without
    that wallet owner having to do anything themselves. Requires an
    already-connected, already-validated key — you can't enable trading on
    a key that doesn't exist or has gone invalid.

    `requester_wallet` defaults to `wallet_address` so existing self-service
    callers (a wallet toggling its own bot) keep working unchanged."""
    if requester_wallet is None:
        requester_wallet = wallet_address
    if requester_wallet != wallet_address and not is_admin(requester_wallet):
        raise ValueError("Not authorized to change this wallet's auto-trade setting")

    doc = user_exchange_keys_collection.find_one({"walletAddress": wallet_address})
    if not doc:
        raise ValueError("Connect a Swyftx key first")
    if enabled and doc.get("status") != "active":
        raise ValueError("Your key isn't active — fix or replace it before enabling auto-trading")

    update = {"autoTradeEnabled": bool(enabled)}
    if enabled:
        update["autoTradeEnabledAt"] = datetime.utcnow()
    user_exchange_keys_collection.update_one(
        {"walletAddress": wallet_address},
        {"$set": update},
    )
    return {"success": True, "autoTradeEnabled": bool(enabled)}


def record_user_trade(wallet_address: str, coin: str, side: str, quantity: float,
                       price: float, tier: int = None, order_id: str = None,
                       source: str = "auto") -> Dict:
    """BUDJU's own record of a trade it placed for this wallet. This ledger
    — not the account's raw balance — is what the bot consults before
    selling, so it can never sell coins the user holds that it didn't buy
    itself. Also backs this wallet's own Activity view.

    `source` distinguishes a real recurring auto-trade ("auto", the
    default — what auto-trade-cron.py always passes) from other origins,
    so Activity can label them distinctly without it looking like the
    bot fired on its own schedule."""
    doc = {
        "walletAddress": wallet_address,
        "coin": coin,
        "side": side,
        "quantity": quantity,
        "price": price,
        "tier": tier,
        "orderId": order_id,
        "source": source,
        "timestamp": datetime.utcnow(),
    }
    user_trades_collection.insert_one(doc)
    return {"success": True}


def get_user_bot_position(wallet_address: str, coin: str) -> float:
    """Net quantity of `coin` this wallet's bot has bought and not yet
    sold, per BUDJU's own ledger — never the raw Swyftx balance. Used to
    cap sells so the bot only ever touches what it itself bought."""
    net = 0.0
    for t in user_trades_collection.find({"walletAddress": wallet_address, "coin": coin}):
        qty = float(t.get("quantity", 0) or 0)
        net += qty if t.get("side") == "buy" else -qty
    return max(0.0, net)


def get_user_avg_cost(wallet_address: str, coin: str) -> float:
    """Weighted average BUY price for `coin` from this wallet's own full
    trade ledger (user_trades_collection, not the 50-entry-capped display
    log in user_trader_state) — same spent/qtyBought formula get_coin_stats()
    uses for the pooled admin account, scoped to one wallet. Backs the
    per-wallet "never sell below cost" guard in the unified auto-trade
    cron. Returns 0 (= unknown, sells allowed) if this wallet has no
    recorded buys for this coin."""
    spent = 0.0
    qty_bought = 0.0
    for t in user_trades_collection.find({"walletAddress": wallet_address, "coin": coin, "side": "buy"}):
        q = float(t.get("quantity", 0) or 0)
        p = float(t.get("price", 0) or 0)
        if q > 0 and p > 0:
            spent += q * p
            qty_bought += q
    return (spent / qty_bought) if qty_bought > 0 else 0.0


def get_user_trade_activity(target_wallet: str, requester_wallet: str) -> List[Dict]:
    """A wallet's own bot-trade activity. Only that wallet itself, or an
    admin, may view it — everyone else gets nothing, not even a count."""
    if requester_wallet != target_wallet and not is_admin(requester_wallet):
        raise ValueError("Not authorized to view this wallet's activity")

    out = []
    for t in user_trades_collection.find({"walletAddress": target_wallet}).sort("timestamp", -1).limit(200):
        out.append({
            "coin": t.get("coin"),
            "side": t.get("side"),
            "quantity": t.get("quantity"),
            "price": t.get("price"),
            "tier": t.get("tier"),
            "orderId": t.get("orderId"),
            "timestamp": t["timestamp"].isoformat() if t.get("timestamp") else None,
        })
    return out


def get_all_users_trade_activity(requester_wallet: str) -> List[Dict]:
    """Admin-only: every connected wallet's bot-trade activity in one feed."""
    if not is_admin(requester_wallet):
        raise ValueError("Admin access required")
    out = []
    for t in user_trades_collection.find({}).sort("timestamp", -1).limit(500):
        out.append({
            "walletAddress": t.get("walletAddress"),
            "coin": t.get("coin"),
            "side": t.get("side"),
            "quantity": t.get("quantity"),
            "price": t.get("price"),
            "tier": t.get("tier"),
            "orderId": t.get("orderId"),
            "timestamp": t["timestamp"].isoformat() if t.get("timestamp") else None,
        })
    return out


# ── Pricing any coin, not just the ~30 in ASSET_CG_IDS ──────────────────────
# A user's Swyftx account can hold anything Swyftx lists (hundreds of
# coins) — not just BUDJU's hand-picked registry. These two functions let
# the bot (and the leaderboard) price and trade whatever a wallet actually
# holds. Resolution is cached forever in `dynamic_coin_registry` so the
# expensive full CoinGecko coin-list lookup only ever runs once per coin,
# across every wallet, for the lifetime of the app.

# Paid CoinGecko plan (any tier — Analyst/Lite/Pro/Enterprise) all serve from
# pro-api.coingecko.com with an x-cg-pro-api-key header, regardless of tier.
# Falls back to the free, keyless public API if no key is configured — the
# free tier's low rate limit is exactly what caused prices (and therefore
# the leaderboard's cash/crypto split) to silently zero out under load.
COINGECKO_API_KEY = os.getenv("COINGECKO_API_KEY", "")
COINGECKO_BASE_URL = (
    "https://pro-api.coingecko.com/api/v3" if COINGECKO_API_KEY else "https://api.coingecko.com/api/v3"
)

# Last-known-good price cache (process-local + shared Mongo), per coin code.
# get_prices_for_coins() used to return {} on ANY CoinGecko failure — one
# flaky free-tier rate limit meant every wallet's crypto priced at $0 for
# that single request: "100% cash, 0% crypto" for every connected wallet
# simultaneously on the Leaderboard AND the Pool Total doughnut AND "My
# Position", self-healing on the next successful request. Confirmed live
# on 2026-10-25 — the leaderboard flipped between a correct ~$25K combined
# value and an all-wallets-100%-cash ~$8.7K value from one page load to the
# next, with no code change in between. A transient price-fetch failure is
# never truer than reusing the last real price we saw a few minutes ago, so
# failures now fall back to this cache instead of zeroing every holding.
_PRICE_CACHE_TTL_S = 120  # how long a price is served without re-fetching
_price_cache: Dict[str, Tuple[float, float]] = {}  # code -> (price, fetchedAtEpochS)
coingecko_price_cache_collection = db["coingecko_price_cache"]

# 24h % change, populated as a side effect of the SAME CoinGecko call
# get_prices_for_coins() already makes (include_24hr_change=true costs
# nothing extra on CoinGecko's /simple/price endpoint — one request,
# two fields back). Kept in its own cache, separate from _price_cache,
# so a display-only read of change% can never alter the price dict
# shape every trading call site depends on.
_change_cache: Dict[str, Tuple[float, float]] = {}  # code -> (pct24h, fetchedAtEpochS)


def _get_cached_prices(codes: List[str]) -> Dict[str, float]:
    """Best-effort last-known price for each code, however stale — used
    only as a fallback when a live fetch fails, never as the primary path."""
    now = time.time()
    result: Dict[str, float] = {}
    missing = []
    for code in codes:
        cached = _price_cache.get(code)
        if cached:
            result[code] = cached[0]
        else:
            missing.append(code)
    if missing:
        try:
            for doc in coingecko_price_cache_collection.find({"_id": {"$in": missing}}):
                price = doc.get("price")
                if price:
                    result[doc["_id"]] = float(price)
                    stamp = doc.get("updatedAt")      # remember how OLD it really is (it used to look brand new after a cold start)
                    fetched = calendar.timegm(stamp.utctimetuple()) if hasattr(stamp, "utctimetuple") else now - 10 * 86400
                    _price_cache[doc["_id"]] = (float(price), fetched)
        except Exception:
            pass
    return result


def get_price_ages(codes: List[str]) -> Dict[str, Optional[float]]:
    """Seconds since each coin's price was really fetched (None if never). Read-only, no network."""
    now = time.time()
    return {c.upper(): (now - _price_cache[c.upper()][1] if c.upper() in _price_cache else None) for c in codes}


def _store_fresh_prices(prices: Dict[str, float]) -> None:
    now = time.time()
    for code, price in prices.items():
        _price_cache[code] = (price, now)
    if not prices:
        return
    try:
        # ONE batched write for every coin (it used to be one database round trip per coin —
        # about 0.2s each, ~13s for 60 coins).
        stamp = datetime.utcnow()
        coingecko_price_cache_collection.bulk_write(
            [UpdateOne({"_id": code}, {"$set": {"price": price, "updatedAt": stamp}}, upsert=True)
             for code, price in prices.items()],
            ordered=False,
        )
    except Exception:
        pass  # Shared cache write failing never blocks the caller


def _coingecko_get(path_and_query: str, timeout: int = 15):
    """GET a CoinGecko endpoint, authenticated with the paid Pro API key
    when configured. Centralizes the base URL/header choice so every call
    site automatically benefits once COINGECKO_API_KEY is set."""
    headers = {"Accept": "application/json"}
    if COINGECKO_API_KEY:
        headers["x-cg-pro-api-key"] = COINGECKO_API_KEY
    req = Request(f"{COINGECKO_BASE_URL}{path_and_query}", headers=headers)
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


_coingecko_coin_list_cache: Optional[List[Dict]] = None


def _get_coingecko_coin_list() -> List[Dict]:
    """Full CoinGecko coin list (id, symbol, name) — ~15k entries. Cached
    in-process only (this is the one-time cost of resolving a brand-new
    coin; after that, resolve_coingecko_id() never needs this again for
    that coin)."""
    global _coingecko_coin_list_cache
    if _coingecko_coin_list_cache is not None:
        return _coingecko_coin_list_cache
    try:
        data = _coingecko_get("/coins/list", timeout=20)
        _coingecko_coin_list_cache = data if isinstance(data, list) else []
    except Exception:
        _coingecko_coin_list_cache = []
    return _coingecko_coin_list_cache


def resolve_coingecko_id(code: str) -> Optional[str]:
    """Map a Swyftx asset code (e.g. "SUI") to a CoinGecko coin id, so any
    coin a connected wallet holds can be priced — not just the static
    ASSET_CG_IDS registry. Resolved once, then cached in
    `dynamic_coin_registry`. A successful resolution is cached forever. A
    "not found" result is only cached for NEGATIVE_CACHE_HOURS and then
    retried — caching it forever was wrong: a transient CoinGecko hiccup
    (rate limit, timeout, or the market-cap tie-break call failing) during
    the FIRST resolution attempt would otherwise permanently block pricing
    for a coin CoinGecko actually lists just fine on any later attempt.
    Confirmed live 2026-10-25: STRK ("starknet") resolves correctly when
    tried fresh, despite a stale cached-null entry blocking it for hours.
    Several coins can share a ticker symbol; when that happens this picks
    whichever candidate has the highest market cap, since that's
    overwhelmingly the coin a licensed AU exchange like Swyftx actually
    lists — never a scam token sharing the same ticker."""
    code = code.upper()
    if code in ASSET_CG_IDS:
        return ASSET_CG_IDS[code]

    cached = dynamic_coin_registry_collection.find_one({"code": code})
    if cached is not None:
        if cached.get("cgId"):
            return cached["cgId"]
        resolved_at = cached.get("resolvedAt")
        if resolved_at and (datetime.utcnow() - resolved_at) < timedelta(hours=NEGATIVE_CACHE_HOURS):
            return None
        # Negative cache expired — fall through and retry below.

    cg_id = None
    try:
        candidates = [c for c in _get_coingecko_coin_list() if str(c.get("symbol", "")).upper() == code]
        if len(candidates) == 1:
            cg_id = candidates[0].get("id")
        elif len(candidates) > 1:
            ids = ",".join(c["id"] for c in candidates if c.get("id"))
            ranked = _coingecko_get(f"/coins/markets?vs_currency=usd&ids={ids}&order=market_cap_desc&per_page=1")
            if isinstance(ranked, list) and ranked:
                cg_id = ranked[0].get("id")
    except Exception:
        cg_id = None

    dynamic_coin_registry_collection.update_one(
        {"code": code},
        {"$set": {"cgId": cg_id, "resolvedAt": datetime.utcnow()}},
        upsert=True,
    )
    return cg_id


def get_prices_for_coins(codes: List[str]) -> Dict[str, float]:
    """Live USD prices for an arbitrary set of coin codes. Resolves any
    code outside ASSET_CG_IDS via resolve_coingecko_id() first, then does
    one combined CoinGecko price fetch for everything — this is what makes
    "any coin a user holds" both tradeable and correctly valued, instead
    of silently pricing at $0 the moment a wallet holds something outside
    the original ~30-coin list.

    Within _PRICE_CACHE_TTL_S of the last successful fetch, every requested
    code is served from cache with no CoinGecko call at all. On a live
    fetch failure (or for any code CoinGecko didn't return this time), falls
    back to the last known price however stale, rather than returning {}
    and letting every caller price that coin at $0."""
    requested = sorted(set(c.upper() for c in codes))
    if not requested:
        return {}

    now = time.time()
    if all(code in _price_cache and now - _price_cache[code][1] < _PRICE_CACHE_TTL_S for code in requested):
        return {code: _price_cache[code][0] for code in requested}

    code_to_cgid: Dict[str, str] = {}
    # Known ids come from the built-in list and ONE bulk database read — not one
    # database round trip per coin (60 coins x ~0.3s was ~19s of the leaderboard).
    unknown = []
    for code in requested:
        if code in ASSET_CG_IDS:
            code_to_cgid[code] = ASSET_CG_IDS[code]
        else:
            unknown.append(code)
    if unknown:
        try:
            for d in dynamic_coin_registry_collection.find({"code": {"$in": unknown}}, {"code": 1, "cgId": 1}):
                if d.get("cgId"):
                    code_to_cgid[d["code"]] = d["cgId"]
        except Exception as e:
            print(f"[prices] registry bulk read error: {e}")
        still = [c for c in unknown if c not in code_to_cgid]
        if still:  # genuinely new / previously-unresolved coins: resolve a few at a time
            with ThreadPoolExecutor(max_workers=min(6, len(still))) as pool:
                for code, cg_id in zip(still, pool.map(resolve_coingecko_id, still)):
                    if cg_id:
                        code_to_cgid[code] = cg_id

    if not code_to_cgid:
        return {}

    ids_param = ",".join(sorted(set(code_to_cgid.values())))
    try:
        # include_24hr_change=true is free on this endpoint — same one
        # request, CoinGecko just adds a second field per coin. Captured
        # into _change_cache below so get_price_changes_for_coins() never
        # needs a CoinGecko call of its own.
        data = _coingecko_get(f"/simple/price?ids={ids_param}&vs_currencies=usd&include_24hr_change=true")
    except Exception:
        return _get_cached_prices(list(code_to_cgid.keys()))

    prices: Dict[str, float] = {}
    changes: Dict[str, float] = {}
    for code, cg_id in code_to_cgid.items():
        entry = data.get(cg_id)
        if entry and entry.get("usd"):
            prices[code] = float(entry["usd"])
            pct = entry.get("usd_24h_change")
            if pct is not None:
                changes[code] = float(pct)

    _store_fresh_prices(prices)
    _store_fresh_changes(changes)

    missing = [c for c in code_to_cgid if c not in prices]
    if missing:
        prices.update(_get_cached_prices(missing))
    return prices


def _store_fresh_changes(changes: Dict[str, float]) -> None:
    now = time.time()
    for code, pct in changes.items():
        _change_cache[code] = (pct, now)


def get_price_changes_for_coins(codes: List[str]) -> Dict[str, float]:
    """24h % change for each code, piggybacking entirely on
    get_prices_for_coins()'s own CoinGecko call — this function never
    issues a request of its own. Call get_prices_for_coins() for the same
    codes first (every caller already does, to price the same holdings) so
    this is a pure cache read. A code with no cached change (never priced,
    or CoinGecko omitted usd_24h_change for it) returns 0.0 rather than
    being left out, so the frontend never needs a null-check."""
    requested = sorted(set(c.upper() for c in codes))
    now = time.time()
    result: Dict[str, float] = {}
    for code in requested:
        cached = _change_cache.get(code)
        # A generous multiple of the price TTL — a slightly stale % change
        # is harmless (it's a display figure, not a trading input), so this
        # favors showing last-known movement over flashing back to 0.0%.
        if cached and now - cached[1] < _PRICE_CACHE_TTL_S * 5:
            result[code] = cached[0]
        else:
            result[code] = 0.0
    return result


# Price-history chart cache, per (code, days) — the Holdings grid's new
# "expand a coin card" feature fetches this on demand (user interaction),
# so it's not covered by get_prices_for_coins()'s cache at all. Cached
# longer than live price (15 min) since a history chart doesn't need to
# be any fresher than that, and CoinGecko's free tier rate limit is easily
# exhausted if every card expand on every page load hit it fresh.
_PRICE_HISTORY_CACHE_TTL_S = 900
_price_history_cache: Dict[Tuple[str, int], Tuple[List[List[float]], float]] = {}


def get_coin_price_history(code: str, days: int = 7) -> Dict:
    """[[timestampMs, priceUsd], ...] for one coin over the last `days`
    days, via CoinGecko's /coins/{id}/market_chart — works for ANY coin
    resolve_coingecko_id() can find, not just the ~30-coin registry, same
    as get_prices_for_coins(). Returns {"code", "points": [...]}; points
    is [] (never an error) if the coin can't be resolved or CoinGecko's
    call fails, so the frontend can show a simple "not enough data"
    message instead of needing its own error-shape handling."""
    code = code.upper()
    days = max(1, min(int(days), 365))
    cache_key = (code, days)

    now = time.time()
    cached = _price_history_cache.get(cache_key)
    if cached and now - cached[1] < _PRICE_HISTORY_CACHE_TTL_S:
        return {"code": code, "points": cached[0]}

    cg_id = resolve_coingecko_id(code)
    if not cg_id:
        return {"code": code, "points": []}

    try:
        data = _coingecko_get(f"/coins/{cg_id}/market_chart?vs_currency=usd&days={days}")
        points = data.get("prices") if isinstance(data, dict) else None
        if not isinstance(points, list):
            points = []
    except Exception:
        # Serve the last good chart rather than nothing, however stale
        if cached:
            return {"code": code, "points": cached[0]}
        return {"code": code, "points": []}

    _price_history_cache[cache_key] = (points, now)
    return {"code": code, "points": points}


# ── Live, non-custodial leaderboard ─────────────────────────────────────────
# Replaces the old pool/NAV leaderboard. No shares, no NAV — just each
# connected wallet's own current holdings, read live from their own account,
# split into cash (USDC/AUD) vs. crypto.


def get_live_leaderboard() -> Dict:
    """Rank every connected wallet with a key on file by current total
    account value (read live from their own Swyftx account), with a
    %cash vs %crypto breakdown. No shares, no NAV — this entirely replaces
    the pool leaderboard for the non-custodial era.

    Deliberately does NOT filter by status="active" here — a wallet
    wrongly marked "invalid" by a past bug (e.g. the 2026-10-25 sortby 400
    misclassification, which flipped EVERY connected wallet's status at
    once) would otherwise never get a chance to self-heal, since it would
    never be attempted again. Each wallet's own try/except already skips
    it safely on a real failure (see `errored` below), and a success
    resets status -> "active" via _mark_key_valid()."""
    docs = list(user_exchange_keys_collection.find({"encryptedApiKey": {"$exists": True}}))

    # One shared price fetch AND one shared asset-ID-to-code fetch for
    # every wallet's holdings, not one per wallet. Skipping the latter
    # used to mean 4 wallets = 4 extra calls to Swyftx's asset list within
    # one request; when that got rate-limited partway through, every
    # wallet from that point on would have every non-cash balance's asset
    # ID silently fail to resolve (see get_holdings()'s docstring) —
    # showing up as a healthy-looking "100% cash, 0% crypto" instead of an
    # error. get_holdings() now caches that fetch globally, so this loop
    # only triggers it once across the whole process regardless of how
    # many wallets are iterated.
    _t0 = time.time()
    all_coins = set()
    wallet_holdings = {}
    for doc, holdings, err in _fetch_wallets_in_parallel(docs, _fetch_one_wallet_holdings):
        wallet = doc.get("walletAddress")
        if err is None:
            wallet_holdings[wallet] = holdings
            all_coins.update(holdings.keys())
            _mark_key_valid(wallet)
        elif isinstance(err, SwyftxAuthError):
            wallet_holdings[wallet] = None
            update = {"lastError": str(err)}
            if not _is_transient_swyftx_error(err):
                update["status"] = "invalid"
            user_exchange_keys_collection.update_one({"walletAddress": wallet}, {"$set": update})
        else:
            wallet_holdings[wallet] = None

    _t1 = time.time()
    prices = get_prices_for_coins(list(all_coins))
    _t2 = time.time()
    aud_to_usd = get_aud_to_usd_rate()
    _t3 = time.time()

    entries = []
    errored = 0
    combined_cash_by_currency = {"AUD": 0.0, "USD": 0.0, "USDC": 0.0, "USDT": 0.0}
    # Per-coin quantity summed across EVERY connected wallet (admin included)
    # — e.g. {"BTC": 0.06023299, ...}. This is what actually backs the
    # "Pool Total" doughnut's dollar figure; coin_totals breaks that same
    # figure down coin-by-coin instead of wallet-by-wallet, so the Holdings
    # grid can show the true combined coin list (ARB, LEVER, STRK, LUMIA,
    # etc. from wallets other than the admin's own) when viewing "Pool",
    # not just whatever the admin's own account happens to hold.
    coin_totals: Dict[str, float] = {}
    coin_holders: Dict[str, int] = {}   # how many wallets hold a meaningful amount (>= $1) of each coin
    for doc in docs:
        wallet = doc.get("walletAddress")
        holdings = wallet_holdings.get(wallet)
        if holdings is None:
            errored += 1
            continue

        cash_value = 0.0
        crypto_value = 0.0
        cash_by_currency = {"AUD": 0.0, "USD": 0.0, "USDC": 0.0, "USDT": 0.0}
        for code, amount in holdings.items():
            if code == "AUD":
                # AUD is worth less than 1 USD — was previously counted
                # 1:1 as USD here, overstating cash value for any wallet
                # holding AUD. Convert at the live rate instead.
                cash_value += amount * aud_to_usd
                cash_by_currency["AUD"] += amount
            elif code in ("USDC", "USD", "USDT"):
                cash_value += amount
                cash_by_currency[code] += amount
            else:
                crypto_value += amount * prices.get(code, 0.0)
                coin_totals[code] = coin_totals.get(code, 0.0) + amount
                if amount * prices.get(code, 0.0) >= 1.0:
                    coin_holders[code] = coin_holders.get(code, 0) + 1

        for k in combined_cash_by_currency:
            combined_cash_by_currency[k] += cash_by_currency[k]

        total_value = cash_value + crypto_value
        entries.append({
            "walletAddress": wallet,
            "walletShort": wallet[:4] + "..." + wallet[-4:] if wallet and len(wallet) > 8 else wallet,
            "totalValue": round(total_value, 2),
            "cashValue": round(cash_value, 2),
            "cryptoValue": round(crypto_value, 2),
            "pctCash": round((cash_value / total_value * 100), 1) if total_value > 0 else 0,
            "pctCrypto": round((crypto_value / total_value * 100), 1) if total_value > 0 else 0,
            "cashByCurrency": {k: round(v, 2) for k, v in cash_by_currency.items()},
            "isAdmin": wallet in ADMIN_WALLETS,
        })

    entries.sort(key=lambda e: e["totalValue"], reverse=True)

    _t4 = time.time()
    coin_changes = get_price_changes_for_coins(list(coin_totals.keys()))
    _t5 = time.time()
    coin_total_list = [
        {
            "code": code,
            "balance": balance,
            "priceUsd": prices.get(code, 0.0),
            "usdValue": round(balance * prices.get(code, 0.0), 2),
            "change24h": round(coin_changes.get(code, 0.0), 2),
            "holders": coin_holders.get(code, 0),
        }
        for code, balance in coin_totals.items()
    ]
    coin_total_list.sort(key=lambda c: c["usdValue"], reverse=True)

    return {
        "entries": entries,
        "walletCount": len(docs),
        "erroredWallets": errored,
        "combinedValue": round(sum(e["totalValue"] for e in entries), 2),
        "cashByCurrency": {k: round(v, 2) for k, v in combined_cash_by_currency.items()},
        "coinTotals": coin_total_list,
        # Where the time went (seconds) — shown by the admin connection check
        "timings": {
            "wallets": round(_t1 - _t0, 1), "prices": round(_t2 - _t1, 1), "audRate": round(_t3 - _t2, 1),
            "changes": round(_t5 - _t4, 1), "coinsPriced": len(all_coins),
        },
    }


leaderboard_cache_collection = db["leaderboard_cache"]
LEADERBOARD_MAX_AGE_S = 15 * 60


value_history_collection = db["wallet_value_history"]


def _record_value_snapshots(data: Dict) -> None:
    """Keep ONE real value reading per wallet per hour (and for the whole pool), so the Home chart can show what the account was truly
    worth over time instead of a straight line. Best-effort: never blocks the leaderboard."""
    from pymongo import UpdateOne
    now = datetime.utcnow()
    hour = now.strftime("%Y%m%d%H")
    ops = []
    for e in data.get("entries") or []:
        w = e.get("walletAddress")
        if w and e.get("totalValue") is not None:
            ops.append(UpdateOne({"_id": f"{w}:{hour}"}, {"$set": {"wallet": w, "at": now, "v": e["totalValue"], "cash": e.get("cashValue"), "crypto": e.get("cryptoValue")}}, upsert=True))
    if data.get("combinedValue") is not None:
        ops.append(UpdateOne({"_id": f"POOL:{hour}"}, {"$set": {"wallet": "POOL", "at": now, "v": data["combinedValue"]}}, upsert=True))
    if ops:
        value_history_collection.bulk_write(ops, ordered=False)


def get_value_history(wallet: str, days: int = 90) -> List[Dict]:
    """Recorded value readings for one wallet (or "POOL"), oldest first."""
    since = datetime.utcnow() - timedelta(days=max(1, min(1500, int(days))))
    docs = value_history_collection.find({"wallet": wallet, "at": {"$gte": since}}, {"at": 1, "v": 1, "est": 1}).sort("at", 1)
    return [({"t": d["at"].isoformat() + "Z", "v": d["v"], "est": True} if d.get("est") else {"t": d["at"].isoformat() + "Z", "v": d["v"]}) for d in docs]


def refresh_leaderboard_cache() -> Dict:
    """Compute the leaderboard now and store it (called by the cron, and on demand)."""
    data = get_live_leaderboard()
    leaderboard_cache_collection.replace_one(
        {"_id": "latest"}, {"_id": "latest", "at": datetime.utcnow(), "data": data}, upsert=True)
    try:
        _record_value_snapshots(data)
    except Exception as e:
        print(f"[value-history] snapshot error: {e}")
    return data


def get_live_leaderboard_cached(fresh: bool = False) -> Dict:
    """The leaderboard from the last snapshot (a few minutes old) — instant. Falls
    back to computing it when there is none or it is too old, or when asked."""
    if not fresh:
        doc = leaderboard_cache_collection.find_one({"_id": "latest"})
        if doc and (datetime.utcnow() - doc["at"]).total_seconds() < LEADERBOARD_MAX_AGE_S:
            return {**doc["data"], "cachedAt": doc["at"].isoformat() + "Z"}
    return refresh_leaderboard_cache()


# ── Wallet cash-flow ledger (lifetime deposited/withdrawn, non-custodial) ───
# First cut of this (Oct 2026) assumed BUDJU had no way to see a connected
# wallet's real Swyftx deposit/withdrawal history and required an admin to
# type lifetime totals in by hand. That assumption was wrong: Swyftx's own
# API (https://docs.swyftx.com.au) publishes GET /history/deposit/ and
# GET /history/withdraw/ — confirmed against Swyftx's live Apiary docs and
# the open-source pyswyft client, which both document these exact paths —
# and the non-custodial model already stores every connected wallet's OWN
# encrypted Swyftx key (user_exchange_keys_collection), so BUDJU can call
# these endpoints with THAT wallet's own credentials, for every wallet, not
# just the admin's. get_user_live_cash_flows() below does that live fetch.
#
# What Swyftx does NOT publish is the exact JSON record schema for these
# two endpoints (their docs show only a wrapper key, e.g. {"deposits": []},
# no field-level example) — so the parser below is intentionally tolerant
# of several plausible field-name variants (matching the camelCase already
# observed elsewhere in Swyftx's API: audValue, availableBalance, assetId)
# and SKIPS (never guesses) any record it can't confidently price. Use
# The admin UI for manually entering/deleting wallet_cash_flows_collection
# entries was removed (Oct 2026) — live Swyftx history is accurate enough
# day-to-day that the override was never needed. get_wallet_cash_flows()
# below still checks this collection first and prefers any entry already
# in it, purely so a pre-existing manual override (if one was ever made)
# keeps working — nothing can write a new one anymore.

def _get_manual_wallet_cash_flows(wallet_address: str) -> Dict:
    """One wallet's admin-entered lifetime deposits/withdrawals (oldest
    first), plus running totals. This is the override ledger — empty for
    any wallet nobody has manually corrected/supplemented."""
    docs = list(
        wallet_cash_flows_collection.find({"walletAddress": wallet_address}).sort("timestamp", 1)
    )
    flows = []
    total_deposited = 0.0
    total_withdrawn = 0.0
    for d in docs:
        amount = float(d.get("amountUsd", 0) or 0)
        if d.get("type") == "deposit":
            total_deposited += amount
        else:
            total_withdrawn += amount
        flows.append({
            "id": str(d["_id"]),
            "type": d.get("type"),
            "amountUsd": amount,
            "timestamp": d["timestamp"].isoformat() if d.get("timestamp") else None,
            "note": d.get("note"),
        })
    return {
        "walletAddress": wallet_address,
        "flows": flows,
        "totalDepositedUsd": round(total_deposited, 2),
        "totalWithdrawnUsd": round(total_withdrawn, 2),
    }


# Live AUD→USD rate, derived from CoinGecko the same way the frontend does
# (BTC/ETH USD vs AUD cross-rate) — cached briefly since it barely moves
# minute to minute and every cash-flow fetch needs it.
_aud_to_usd_cache = {"rate": 0.65, "expiry": 0.0}


def get_aud_to_usd_rate() -> float:
    now = time.time()
    if now < _aud_to_usd_cache["expiry"]:
        return _aud_to_usd_cache["rate"]
    try:
        data = _coingecko_get("/simple/price?ids=bitcoin,ethereum&vs_currencies=usd,aud")
        ref = (data.get("bitcoin") or {}) if isinstance(data, dict) else {}
        if not ref.get("usd") or not ref.get("aud"):
            ref = (data.get("ethereum") or {}) if isinstance(data, dict) else {}
        if ref.get("usd") and ref.get("aud"):
            rate = float(ref["usd"]) / float(ref["aud"])
            _aud_to_usd_cache["rate"] = rate
            _aud_to_usd_cache["expiry"] = now + 300
    except Exception:
        pass  # Keep the last known (or default) rate — never block a cash-flow fetch on this
    return _aud_to_usd_cache["rate"]


# Swyftx's real "History Entry" response shape — confirmed directly from
# its Apiary API docs' typed data-structure definition (not just an example
# body, which the docs reuse as unhelpful copy-pasted boilerplate across
# unrelated endpoints): {"asset": <numeric id>, "amount": <number>,
# "updated": <unix epoch>, "actionType": "Deposit"|"Withdrawal"|...,
# "status": <1-11 enum>}. An earlier version of this parser guessed wrong
# field names entirely (assetId/currency/createdAt/audValue, string status)
# and silently skipped every real record as a result — these are the
# verified names, with the old guesses kept only as defensive fallbacks.
_HISTORY_STATUS_COMPLETED = 2  # "Processed and completed" — the only status that means money actually moved
_CASH_FLOW_FAILED_STATUS_STRINGS = {"failed", "cancelled", "canceled", "rejected", "expired", "declined", "pending"}


def _history_record_is_settled(rec: Dict) -> bool:
    """True only for a fully completed transfer. Swyftx's real schema uses
    a NUMERIC status enum (2 = Processed and completed; 1/6/7/8/9 are
    Created/Pending variants, 3/4/5 are Rejected/Failed, 10 is Refunded) —
    none of those besides 2 represent money that has actually moved, so
    counting them would overstate lifetime deposited/withdrawn."""
    status = rec.get("status")
    if isinstance(status, bool):
        return True
    if isinstance(status, (int, float)):
        return int(status) == _HISTORY_STATUS_COMPLETED
    if isinstance(status, str):
        s = status.strip().lower()
        if s in ("completed", "processed", "processed and completed", "success", "settled"):
            return True
        return s not in _CASH_FLOW_FAILED_STATUS_STRINGS
    return True


def _history_record_matches_flow_type(rec: Dict, flow_type: str) -> bool:
    """Cross-check against the record's own `actionType`, if present — the
    enum includes more than just Deposit/Withdrawal ("..." in Swyftx's
    docs), so a record whose actionType clearly contradicts which endpoint
    returned it (e.g. actionType=Withdrawal from /history/deposit/) is
    dropped rather than silently mis-labelled."""
    action = rec.get("actionType")
    if not isinstance(action, str) or not action:
        return True
    action = action.strip().lower()
    if flow_type == "deposit":
        return action != "withdrawal"
    return action != "deposit"


def _history_record_currency(rec: Dict, asset_map: Dict[str, str]) -> str:
    """Resolve this record's asset to a coin code. Swyftx's real schema
    identifies the asset only by the numeric `asset` id (the same id->code
    map get_holdings() already resolves via) — not a currency/code string.
    Those string-keyed shapes are kept as fallbacks in case of API drift."""
    asset_id = rec.get("asset")
    if asset_id is not None and not isinstance(asset_id, dict):
        code = asset_map.get(str(asset_id), "")
        if code:
            return code.upper()
    for key in ("currency", "assetCode", "code"):
        v = rec.get(key)
        if isinstance(v, str) and v:
            return v.upper()
    if isinstance(asset_id, dict) and asset_id.get("code"):
        return str(asset_id["code"]).upper()
    legacy_id = rec.get("assetId") if rec.get("assetId") is not None else rec.get("asset_id")
    if legacy_id is not None:
        return asset_map.get(str(legacy_id), "")
    return ""


price_history_cache_collection = db["price_history_cache"]
_HIST_CACHE_TTL_H = 24


def _hist_series(key: str, need_from: str, fetch) -> Dict[str, float]:
    """A daily {day: price} series, cached 24h in Mongo and refetched if it does not reach back to `need_from`.
    Never raises: on any problem it returns the last stored series, or {} (callers then use today's rate/price)."""
    doc = None
    try:
        doc = price_history_cache_collection.find_one({"_id": key})
        if doc and doc.get("from") and doc["from"] <= need_from and doc.get("at") and (datetime.utcnow() - doc["at"]) < timedelta(hours=_HIST_CACHE_TTL_H):
            return doc.get("points") or {}
        points = fetch()
        if points:
            price_history_cache_collection.replace_one({"_id": key}, {"_id": key, "at": datetime.utcnow(), "from": need_from, "points": points}, upsert=True)
            return points
    except Exception as e:
        print(f"[history-price] {key}: {type(e).__name__}: {e}")
    return (doc or {}).get("points") or {}


def _fetch_fx_history(need_from: str) -> Dict[str, float]:
    from historical_pricing import fx_series_from_frankfurter
    last = None
    for url in (f"https://api.frankfurter.dev/v1/{need_from}..?base=AUD&symbols=USD", f"https://api.frankfurter.app/{need_from}..?from=AUD&to=USD"):
        try:
            with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=8) as resp:
                series = fx_series_from_frankfurter(json.loads(resp.read().decode()))
            if series:
                return series
        except Exception as e:
            last = e
    raise RuntimeError(f"AUD/USD history unavailable: {last}")


def _fetch_coin_history(code: str, need_from: str) -> Dict[str, float]:
    from historical_pricing import daily_series
    cg = resolve_coingecko_id(code)
    if not cg:
        return {}
    start = int(datetime.strptime(need_from, "%Y-%m-%d").timestamp()) - 86400
    data = _coingecko_get(f"/coins/{cg}/market_chart/range?vs_currency=usd&from={start}&to={int(time.time())}", timeout=20)
    return daily_series(data.get("prices") or [])


def _history_record_amount_usd(
    rec: Dict, currency: str, aud_to_usd: float, crypto_prices: Dict[str, float],
    ts=None, fx_hist: Optional[Dict[str, float]] = None, px_hist: Optional[Dict[str, Dict[str, float]]] = None,
) -> Optional[float]:
    """USD value of one deposit/withdrawal record. Swyftx's real `amount`
    field is in the asset's OWN units (no ready-made USD/AUD value) —
    priced here as: USDC/USD/USDT 1:1, AUD at that day's exchange rate, any other
    coin (a direct crypto deposit/withdrawal) at its price on that day (Nov 2026: was today's rate/price,
    which drifted from Swyftx's own figures); today's rate/price is the fallback when a day is unknown.
    Returns None only if no amount can be read at all."""
    raw_amount = None
    for key in ("amount", "quantity"):
        if key in rec:
            try:
                raw_amount = abs(float(rec[key]))
                break
            except (TypeError, ValueError):
                continue
    if raw_amount is None:
        return None

    # On the record's OWN day when daily rates/prices are available (this is how Swyftx values it), otherwise today's.
    from historical_pricing import price_amount
    priced = price_amount(raw_amount, currency, ts, aud_to_usd, crypto_prices, fx_hist, px_hist)
    if priced is not None:
        return priced

    # Legacy fallback — an alternate response shape that ships a ready-made
    # AUD reference value instead of a resolvable currency code.
    for key in ("audValue", "aud_value", "amountAud", "value"):
        if key in rec:
            try:
                aud = abs(float(rec[key]))
                if aud > 0:
                    return round(aud * aud_to_usd, 2)
            except (TypeError, ValueError):
                continue

    return None


def _history_record_timestamp(rec: Dict) -> Optional[str]:
    """Swyftx's real schema calls this field `updated` — a Unix epoch
    number (seconds or milliseconds; magnitude-detected), not an ISO
    string. Other key names/shapes are kept as defensive fallbacks."""
    for key in ("updated", "time", "createdAt", "created_at", "timestamp", "created"):
        v = rec.get(key)
        if v is None or v == "":
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            epoch = float(v) / 1000.0 if v > 10_000_000_000 else float(v)
            try:
                return datetime.utcfromtimestamp(epoch).isoformat()
            except (OverflowError, OSError, ValueError):
                continue
        return str(v)
    date_part = rec.get("Date") or rec.get("date")
    time_part = rec.get("Time") or rec.get("time")
    if date_part and time_part:
        return f"{date_part}T{time_part}"
    return None


_live_cash_flow_cache: Dict[str, Tuple[Dict, float]] = {}
_LIVE_CASH_FLOW_TTL = 120  # seconds — a wallet's history doesn't change fast enough to need fresher reads


def get_user_live_cash_flows(wallet_address: str) -> Dict:
    """Live lifetime deposited/withdrawn for one wallet, fetched straight
    from THEIR OWN Swyftx deposit/withdrawal history via their own key — no
    admin data entry required. See the module docstring above this section
    for the real endpoints used and the parsing caveats."""
    now = time.time()
    cached = _live_cash_flow_cache.get(wallet_address)
    if cached and now < cached[1]:
        return cached[0]

    client = _get_user_swyftx_client(wallet_address)
    try:
        asset_map = client.get_asset_map()
    except Exception:
        asset_map = {}

    try:
        deposits_raw = client.get_deposit_history()
        withdrawals_raw = client.get_withdrawal_history()
    except SwyftxAuthError as e:
        update = {"lastError": str(e)}
        if not _is_transient_swyftx_error(e):
            update["status"] = "invalid"
        user_exchange_keys_collection.update_one({"walletAddress": wallet_address}, {"$set": update})
        raise ValueError(f"Could not fetch your Swyftx deposit/withdrawal history: {e}")
    _mark_key_valid(wallet_address)

    aud_to_usd = get_aud_to_usd_rate()
    all_records = [(r, "deposit") for r in deposits_raw] + [(r, "withdrawal") for r in withdrawals_raw]

    # One shared price fetch for every non-cash currency seen across both
    # lists, not one CoinGecko call per record.
    currencies = {_history_record_currency(rec, asset_map) for rec, _ in all_records}
    crypto_codes = [c for c in currencies if c and c not in ("USDC", "USD", "USDT", "AUD")]
    crypto_prices = get_prices_for_coins(crypto_codes) if crypto_codes else {}

    flows: List[Dict] = []
    skipped = 0

    # Daily AUD/USD rates and daily coin prices from the earliest record on, so each deposit/withdrawal is valued on ITS day.
    fx_hist: Dict[str, float] = {}
    px_hist: Dict[str, Dict[str, float]] = {}
    try:
        from historical_pricing import day_key
        days = [d for d in (day_key(_history_record_timestamp(r)) for r, _ in all_records) if d]
        if days:
            first_day = min(days)
            if any(_history_record_currency(r, asset_map) == "AUD" for r, _ in all_records):
                fx_hist = _hist_series("fx:AUDUSD", first_day, lambda: _fetch_fx_history(first_day))
            for c in crypto_codes:
                px_hist[c] = _hist_series(f"px:{c}", first_day, lambda c=c: _fetch_coin_history(c, first_day))
    except Exception as e:
        print(f"[cash-flows] historical pricing unavailable, using today's rates: {e}")

    for rec, flow_type in all_records:
        if not _history_record_is_settled(rec):
            continue  # Pending/failed/rejected/refunded — not a parse failure, correctly excluded
        if not _history_record_matches_flow_type(rec, flow_type):
            continue
        currency = _history_record_currency(rec, asset_map)
        ts = _history_record_timestamp(rec)
        amount_usd = _history_record_amount_usd(rec, currency, aud_to_usd, crypto_prices, ts=ts, fx_hist=fx_hist, px_hist=px_hist)
        if amount_usd is None or amount_usd <= 0 or not ts:
            skipped += 1
            continue
        flows.append({
            "id": str(rec.get("uuid") or rec.get("id") or f"{flow_type}-{len(flows)}"),
            "type": flow_type,
            "amountUsd": amount_usd,
            "timestamp": ts,
            "note": currency or None,
        })

    flows.sort(key=lambda f: f["timestamp"])
    total_deposited = round(sum(f["amountUsd"] for f in flows if f["type"] == "deposit"), 2)
    total_withdrawn = round(sum(f["amountUsd"] for f in flows if f["type"] == "withdrawal"), 2)

    result = {
        "walletAddress": wallet_address,
        "flows": flows,
        "totalDepositedUsd": total_deposited,
        "totalWithdrawnUsd": total_withdrawn,
        "parseWarnings": skipped,
    }
    _live_cash_flow_cache[wallet_address] = (result, now + _LIVE_CASH_FLOW_TTL)
    return result


def get_wallet_cash_flows(wallet_address: str) -> Dict:
    """One wallet's lifetime deposited/withdrawn + flows. Prefers an
    admin-entered manual override (if any exist for this wallet — e.g. to
    correct a bad live parse, or record pre-Swyftx history); otherwise
    fetches live from the wallet's own Swyftx account. If neither is
    available (no key on file, or the live fetch fails), returns the empty
    manual result with an `error` describing why live wasn't available."""
    manual = _get_manual_wallet_cash_flows(wallet_address)
    if manual["flows"]:
        manual["source"] = "manual"
        return manual

    try:
        live = get_user_live_cash_flows(wallet_address)
        live["source"] = "live"
        return live
    except Exception as e:
        manual["source"] = "manual"
        manual["error"] = str(e)
        return manual


def get_community_cash_flows() -> Dict:
    """Aggregate lifetime deposited/withdrawn across every wallet that has
    EITHER a Swyftx key on file (live-fetched) OR a manual override
    recorded — not assumed to cover every connected wallet, since a wallet
    with a revoked/missing key and no manual entry has nothing to read.

    Not filtered to status="active" — see get_live_leaderboard()'s
    docstring for why."""
    active_wallets = {
        d.get("walletAddress")
        for d in user_exchange_keys_collection.find({"encryptedApiKey": {"$exists": True}}, {"walletAddress": 1})
    }
    manual_wallets = {
        d.get("walletAddress")
        for d in wallet_cash_flows_collection.find({}, {"walletAddress": 1})
    }

    per_wallet: Dict[str, Dict] = {}
    all_flows: List[Dict] = []
    total_deposited = 0.0
    total_withdrawn = 0.0

    wallets = [w for w in (active_wallets | manual_wallets) if w]
    for wallet, result, err in _fetch_wallets_in_parallel(wallets, get_wallet_cash_flows):
        # get_wallet_cash_flows() already catches its own Swyftx errors and
        # falls back to the manual/empty result — `err` here would only
        # ever fire on a genuinely unexpected bug, not a normal API failure.
        if err is not None or not result or not result.get("flows"):
            continue
        per_wallet[wallet] = {
            "depositedUsd": result["totalDepositedUsd"],
            "withdrawnUsd": result["totalWithdrawnUsd"],
            "source": result.get("source", "manual"),
        }
        total_deposited += result["totalDepositedUsd"]
        total_withdrawn += result["totalWithdrawnUsd"]
        all_flows.extend(result["flows"])

    all_flows.sort(key=lambda f: f.get("timestamp") or "")
    timeline: List[Dict] = []
    cum_deposited = 0.0
    cum_withdrawn = 0.0
    for f in all_flows:
        if f["type"] == "deposit":
            cum_deposited += f["amountUsd"]
        else:
            cum_withdrawn += f["amountUsd"]
        timeline.append({
            "timestamp": f["timestamp"],
            "type": f["type"],
            "amountUsd": round(f["amountUsd"], 2),
            "cumulativeDepositedUsd": round(cum_deposited, 2),
            "cumulativeWithdrawnUsd": round(cum_withdrawn, 2),
        })

    return {
        "walletsWithData": len(per_wallet),
        "perWallet": per_wallet,
        "totalDepositedUsd": round(total_deposited, 2),
        "totalWithdrawnUsd": round(total_withdrawn, 2),
        "timeline": timeline,
    }


# ── Signals / Copy Trading (Phase 1) ────────────────────────────────────────
# Public, read-only leaderboard of auto-sourced Solana wallets + a paper
# trading sandbox that mirrors their buys/sells with simulated USDC, no real
# funds. See api/copytrade_dune.py (seed list), api/copytrade_filters.py
# (wash-trade/bot filtering), api/copytrade_helius.py (webhook + swap
# parsing) and api/copytrade_engine.py (entry/exit decisions) for the logic
# that calls into these accessors. Everything here follows the same
# "every DB access goes through database.py" rule as the rest of the file.

import copytrade_filters

COPYTRADE_STATE_ID = "copytrade"


def get_copytrade_state() -> Dict:
    doc = copytrade_state_collection.find_one({"_id": COPYTRADE_STATE_ID}) or {}
    return {
        "walletsRefreshedAt": doc.get("walletsRefreshedAt"),
        "heliusWebhookId": doc.get("heliusWebhookId"),
        "heliusAddressesHash": doc.get("heliusAddressesHash"),
    }


def save_copytrade_state(updates: Dict) -> None:
    copytrade_state_collection.update_one(
        {"_id": COPYTRADE_STATE_ID},
        {"$set": {**updates, "updatedAt": datetime.utcnow()}},
        upsert=True,
    )


def record_copytrade_webhook_ping(auth_ok: bool, item_count: int = 0, error: str = None) -> None:
    """Every single POST api/copytrade-webhook.py receives, regardless of
    outcome -- including a rejected-auth attempt. The DB-side event count
    (copytrade_events_collection) alone can't tell "Helius never called us"
    apart from "Helius called us but every delivery got rejected/ignored
    before being recorded" -- this does. Separate counters for auth-failed
    deliveries vs. successfully-authed ones so a secret mismatch between
    what Helius echoes back and COPYTRADE_WEBHOOK_SECRET shows up clearly
    instead of looking identical to zero deliveries at all."""
    now = datetime.utcnow()
    inc = {"webhookPingCountAuthFail": 1} if not auth_ok else {"webhookPingCountOk": 1, "webhookPingItemsTotal": item_count}
    update = {"$inc": inc, "$set": {"lastWebhookPingAt": now, "lastWebhookPingAuthOk": auth_ok}}
    if error:
        update["$set"]["lastWebhookPingError"] = error[:300]
    copytrade_state_collection.update_one({"_id": COPYTRADE_STATE_ID}, update, upsert=True)


def upsert_copytrade_wallets(candidates: List[Dict]) -> Dict:
    """Insert newly-seen tracked wallets, touch lastSeenAt on known ones.
    `candidates`: [{"address", "label"?, "source", "sourceQueryId"?}].
    Never overwrites an existing wallet's status/stats/filterFlags — those
    are only ever changed by the filter pipeline or by closing a paper
    position, not by re-seeding from Dune."""
    inserted = 0
    touched = 0
    for c in candidates:
        address = (c.get("address") or "").strip()
        if not address:
            continue
        now = datetime.utcnow()
        existing = copytrade_wallets_collection.find_one({"address": address})
        if existing:
            copytrade_wallets_collection.update_one(
                {"address": address}, {"$set": {"lastSeenAt": now}}
            )
            touched += 1
            continue
        copytrade_wallets_collection.insert_one({
            "address": address,
            "label": c.get("label") or f"{address[:4]}...{address[-4:]}",
            "source": c.get("source", "manual"),
            "sourceQueryId": c.get("sourceQueryId"),
            "firstSeenAt": now,
            "lastSeenAt": now,
            # Pending review by the filter pipeline — not shown on the
            # public leaderboard until it's run at least once.
            "status": "pending",
            "filterFlags": {},
            "stats": {
                "trades": 0, "wins": 0, "losses": 0,
                "totalPnlUsd": 0.0, "winRate": 0.0, "avgHoldMinutes": 0.0,
            },
        })
        inserted += 1
    return {"inserted": inserted, "touched": touched}


def get_copytrade_wallets_for_filtering(limit: int = 500) -> List[Dict]:
    """Wallets in 'pending' status (newly seeded, not yet scored) plus any
    'active'/'excluded' wallet whose stats have moved enough trades since
    last scored to be worth re-checking. Phase 1 keeps this simple: anything
    not already excluded gets re-scored every filter pass."""
    return list(
        copytrade_wallets_collection.find({"status": {"$ne": "excluded"}}).limit(limit)
    )


def apply_copytrade_filter_result(address: str, flags: Dict, status: str, reason: Optional[str] = None) -> None:
    update = {"filterFlags": flags, "status": status, "filteredAt": datetime.utcnow()}
    if reason:
        update["excludeReason"] = reason
    else:
        update["excludeReason"] = None
    copytrade_wallets_collection.update_one({"address": address}, {"$set": update})


def get_copytrade_wallet(address: str) -> Optional[Dict]:
    return copytrade_wallets_collection.find_one({"address": address})


def get_trackable_copytrade_wallet_addresses() -> List[str]:
    """Every wallet the Helius webhook should be watching — "pending"
    (freshly seeded, not yet scored) AND "active" (already proven),
    everything except "excluded". This is deliberately NOT status="active"
    only: a brand-new wallet needs its swaps actually flowing in via the
    webhook before it can ever accumulate the 10 closed trades
    copytrade_filters.MIN_TRADES_TO_SCORE requires to be promoted out of
    "pending" — tracking active-only wallets would mean no wallet could
    ever earn its first trade, a permanent bootstrap deadlock."""
    return [
        d["address"] for d in
        copytrade_wallets_collection.find({"status": {"$ne": "excluded"}}, {"address": 1})
    ]


def get_active_copytrade_wallet_addresses() -> List[str]:
    """Wallets that have PASSED the filter and appear on the public
    leaderboard. NOT the right set for Helius webhook tracking — see
    get_trackable_copytrade_wallet_addresses() for that."""
    return [
        d["address"] for d in
        copytrade_wallets_collection.find({"status": "active"}, {"address": 1})
    ]


def record_copytrade_event(event: Dict) -> bool:
    """Insert a raw swap event. Returns False (no-op) if this signature was
    already ingested — Helius can and does retry webhook deliveries."""
    try:
        copytrade_events_collection.insert_one({**event, "createdAt": datetime.utcnow()})
        return True
    except DuplicateKeyError:
        return False


def set_copytrade_event_outcome(signature: str, outcome: str, reason: str = "", symbol: str = "") -> None:
    """Remember what BUDJU did with a swap (copied / skipped / closed) so the
    Signals Live Activity feed can show it."""
    try:
        copytrade_events_collection.update_one(
            {"signature": signature},
            {"$set": {"outcome": outcome, "reason": reason[:120], "tokenSymbol": symbol}},
        )
    except Exception as e:
        print(f"[copytrade] outcome save error: {e}")


def get_copytrade_activity(limit: int = 80) -> Dict:
    """Public — newest swaps by tracked wallets (copied or not)."""
    names = {d["address"]: d.get("label") for d in copytrade_wallets_collection.find({}, {"address": 1, "label": 1})}
    out = []
    min_ts = time.time() - 7 * 86400
    for d in copytrade_events_collection.find({"$or": [{"blockTime": {"$gte": min_ts}}, {"blockTime": {"$exists": False}}]}).sort("createdAt", -1).limit(limit):
        w = d.get("walletAddress", "")
        bt = d.get("blockTime")
        out.append({
            "wallet": w,
            "walletLabel": names.get(w),
            "side": d.get("side"),
            "tokenMint": d.get("tokenMint"),
            "tokenSymbol": d.get("tokenSymbol") or "",
            "amountUsd": d.get("amountUsd") or 0,
            "outcome": d.get("outcome") or "seen",
            "convergence": d.get("convergence") or 0,
            "reason": d.get("reason") or "",
            "time": datetime.utcfromtimestamp(bt).isoformat() + "Z" if isinstance(bt, (int, float)) else d["createdAt"].isoformat() + "Z",
        })
    return {"activity": out}


def get_open_copytrade_position(wallet_address: str, token_mint: str) -> Optional[Dict]:
    return copytrade_positions_collection.find_one({
        "walletAddress": wallet_address, "tokenMint": token_mint, "status": "open",
    })


def open_copytrade_position(doc: Dict) -> Optional[Dict]:
    """Opens a new paper position, unless this wallet already has one open
    on this token (avoids piling up duplicate paper buys off repeated
    signals for the same position)."""
    if get_open_copytrade_position(doc["walletAddress"], doc["tokenMint"]):
        return None
    now = datetime.utcnow()
    full = {
        **doc,
        "status": "open",
        "entryAt": now,
        "currentPriceUsd": doc.get("entryPriceUsd"),
        "lastPricedAt": now,
    }
    res = copytrade_positions_collection.insert_one(full)
    full["_id"] = res.inserted_id
    return full


def get_open_copytrade_positions(token_mints: Optional[List[str]] = None) -> List[Dict]:
    query: Dict = {"status": "open"}
    if token_mints is not None:
        query["tokenMint"] = {"$in": token_mints}
    return list(copytrade_positions_collection.find(query))


def update_copytrade_position_price(position_id, price_usd: float) -> None:
    copytrade_positions_collection.update_one(
        {"_id": position_id},
        {"$set": {"currentPriceUsd": price_usd, "lastPricedAt": datetime.utcnow()}},
    )


def close_copytrade_position(position: Dict, exit_price_usd: float, reason: str) -> Dict:
    """Closes a paper position and rolls its P&L into the wallet's running
    leaderboard stats (so the public leaderboard is a cheap read, never a
    live aggregation over every trade ever made)."""
    entry_price = position.get("entryPriceUsd") or 0
    entry_usd = position.get("entryAmountUsd") or 0
    pnl_pct = ((exit_price_usd - entry_price) / entry_price * 100) if entry_price else 0.0
    pnl_usd = entry_usd * (pnl_pct / 100)
    now = datetime.utcnow()
    hold_minutes = max(0.0, (now - position["entryAt"]).total_seconds() / 60) if position.get("entryAt") else 0.0

    copytrade_positions_collection.update_one(
        {"_id": position["_id"]},
        {"$set": {
            "status": "closed",
            "exitPriceUsd": exit_price_usd,
            "exitAt": now,
            "exitReason": reason,
            "pnlUsd": round(pnl_usd, 4),
            "pnlPct": round(pnl_pct, 2),
            "holdMinutes": round(hold_minutes, 1),
        }},
    )

    wallet = copytrade_wallets_collection.find_one({"address": position["walletAddress"]})
    stats = (wallet or {}).get("stats") or {}
    trades = stats.get("trades", 0) + 1
    wins = stats.get("wins", 0) + (1 if pnl_usd > 0 else 0)
    losses = stats.get("losses", 0) + (1 if pnl_usd <= 0 else 0)
    total_pnl = round(stats.get("totalPnlUsd", 0.0) + pnl_usd, 4)
    prev_avg_hold = stats.get("avgHoldMinutes", 0.0)
    avg_hold = ((prev_avg_hold * (trades - 1)) + hold_minutes) / trades if trades else 0.0
    copytrade_wallets_collection.update_one(
        {"address": position["walletAddress"]},
        {"$set": {
            "stats": {
                "trades": trades, "wins": wins, "losses": losses,
                "totalPnlUsd": total_pnl,
                "winRate": round((wins / trades) * 100, 1) if trades else 0.0,
                "avgHoldMinutes": round(avg_hold, 1),
            },
        }},
    )
    return {"pnlUsd": round(pnl_usd, 4), "pnlPct": round(pnl_pct, 2)}


def reset_copytrade_helius_state() -> None:
    """Force the next webhook sync to run from scratch, ignoring whatever
    the current copytrade_state says — clears the wallet-refresh gate
    timestamp (so the hourly "already refreshed recently" check doesn't
    skip it) and the stored webhook id/address hash (so the "unchanged,
    skip" check doesn't treat a previously-"successful" sync as still
    valid). Needed after fixing a bug in sync_helius_webhook/its target
    host, where the stored state reflects a sync that returned "ok" while
    actually talking to a broken host — that stale state would otherwise
    make every future cron tick skip re-syncing forever, since nothing
    about the tracked-wallet list itself ever changed."""
    copytrade_state_collection.update_one(
        {"_id": COPYTRADE_STATE_ID},
        {"$set": {"heliusWebhookId": None, "heliusAddressesHash": None, "walletsRefreshedAt": None}},
        upsert=True,
    )


def get_copytrade_debug() -> Dict:
    """Admin-only diagnostic: raw copytrade_state, wallet status counts,
    and a few pending wallets' own trade counts/last-seen timestamps --
    everything needed to tell FROM THE DATABASE SIDE where the Signals
    pipeline might be stuck (seeding never ran? webhook never synced?
    wallets seeded but zero swaps ever recorded?) without needing server
    log access. Combined with copytrade_helius.list_helius_webhooks()
    (the view from Helius's own side) in the API layer above this."""
    state = copytrade_state_collection.find_one({"_id": COPYTRADE_STATE_ID}) or {}
    status_counts = {
        s: copytrade_wallets_collection.count_documents({"status": s})
        for s in ("pending", "active", "excluded")
    }
    sample_pending = list(
        copytrade_wallets_collection.find({"status": "pending"}, {"address": 1, "stats": 1, "lastSeenAt": 1})
        .sort("lastSeenAt", -1)
        .limit(5)
    )
    return {
        "walletsRefreshedAt": state.get("walletsRefreshedAt").isoformat() if state.get("walletsRefreshedAt") else None,
        "heliusWebhookId": state.get("heliusWebhookId"),
        "heliusAddressesHash": state.get("heliusAddressesHash"),
        "walletStatusCounts": status_counts,
        "totalEvents": copytrade_events_collection.count_documents({}),
        "totalPositions": copytrade_positions_collection.count_documents({}),
        "openPositions": copytrade_positions_collection.count_documents({"status": "open"}),
        # Raw delivery counters -- tells "Helius never called us" apart from
        # "Helius called us but every delivery was rejected/ignored". See
        # record_copytrade_webhook_ping()'s docstring.
        "webhookPings": {
            "lastPingAt": state.get("lastWebhookPingAt").isoformat() if state.get("lastWebhookPingAt") else None,
            "lastPingAuthOk": state.get("lastWebhookPingAuthOk"),
            "lastPingError": state.get("lastWebhookPingError"),
            "countAuthOk": state.get("webhookPingCountOk", 0),
            "countAuthFail": state.get("webhookPingCountAuthFail", 0),
            "itemsTotal": state.get("webhookPingItemsTotal", 0),
        },
        "samplePendingWallets": [
            {
                "address": d["address"],
                "trades": d.get("stats", {}).get("trades", 0),
                "lastSeenAt": d.get("lastSeenAt").isoformat() if d.get("lastSeenAt") else None,
            }
            for d in sample_pending
        ],
    }


def get_copytrade_status_facts() -> Dict:
    """Public, aggregate-only facts about the Signals pipeline (counts and
    timestamps — no addresses, no secrets) for signals_status.compute_verdict()
    and the Signals page's live status card."""
    state = copytrade_state_collection.find_one({"_id": COPYTRADE_STATE_ID}) or {}
    cutoff = datetime.utcnow() - timedelta(hours=24)
    last_event = copytrade_events_collection.find_one({}, {"createdAt": 1}, sort=[("createdAt", -1)])
    last_open = copytrade_positions_collection.find_one({}, {"entryAt": 1}, sort=[("entryAt", -1)])
    return {
        "trackedWallets": copytrade_wallets_collection.count_documents({}),
        "pendingWallets": copytrade_wallets_collection.count_documents({"status": "pending"}),
        "activeWallets": copytrade_wallets_collection.count_documents({"status": "active"}),
        "webhookId": state.get("heliusWebhookId"),
        "webhookUrl": state.get("heliusWebhookUrl"),
        "walletsRefreshedAt": state.get("walletsRefreshedAt"),
        "lastCronAt": state.get("lastCronAt"),
        "lastWebhookSyncError": state.get("lastWebhookSyncError"),
        "pingsOk": state.get("webhookPingCountOk", 0),
        "pingsAuthFail": state.get("webhookPingCountAuthFail", 0),
        "lastPingAt": state.get("lastWebhookPingAt"),
        "eventsTotal": copytrade_events_collection.count_documents({}),
        "events24h": copytrade_events_collection.count_documents({"createdAt": {"$gte": cutoff}}),
        "lastEventAt": (last_event or {}).get("createdAt"),
        "openPositions": copytrade_positions_collection.count_documents({"status": "open"}),
        "closedPositions": copytrade_positions_collection.count_documents({"status": "closed"}),
        "opened24h": copytrade_positions_collection.count_documents({"entryAt": {"$gte": cutoff}}),
        "closed24h": copytrade_positions_collection.count_documents({"exitAt": {"$gte": cutoff}}),
        "lastOpenedAt": (last_open or {}).get("entryAt"),
        "lastPullAt": state.get("lastPullAt"),
        "pullWallets": state.get("lastPullWallets", 0),
        "pullSwaps": state.get("lastPullSwaps", 0),
        "pullError": state.get("lastPullError"),
        "convergence24h": copytrade_events_collection.count_documents({"createdAt": {"$gte": cutoff}, "convergence": {"$gte": 1}}),
        "finderLastAt": state.get("lastFinderAt"),
        "finderAddedTotal": state.get("finderTotalAdded", 0),
        "finderLastAdded": state.get("finderLastAdded", 0),
        "finderPools": state.get("finderPools", 0),
        "finderError": state.get("finderError"),
    }


def get_copytrade_status() -> Dict:
    from signals_status import compute_verdict
    facts = get_copytrade_status_facts()
    now = datetime.utcnow()

    def iso(v):
        return v.isoformat() + "Z" if isinstance(v, datetime) else None

    return {
        "verdict": compute_verdict(facts, now),
        "wallets": {k: facts[k] for k in ("trackedWallets", "pendingWallets", "activeWallets")},
        "webhook": {
            "connected": bool(facts["webhookId"]),
            "deliveriesOk": facts["pingsOk"],
            "deliveriesRejected": facts["pingsAuthFail"],
            "lastDeliveryAt": iso(facts["lastPingAt"]),
            "lastSyncError": facts["lastWebhookSyncError"],
        },
        "events": {"total": facts["eventsTotal"], "last24h": facts["events24h"], "lastAt": iso(facts["lastEventAt"])},
        "paperTrades": {
            "open": facts["openPositions"], "closed": facts["closedPositions"],
            "opened24h": facts["opened24h"], "closed24h": facts["closed24h"],
            "lastOpenedAt": iso(facts["lastOpenedAt"]),
        },
        "jobs": {"walletRefreshAt": iso(facts["walletsRefreshedAt"]), "pricingJobAt": iso(facts["lastCronAt"])},
        "pull": {"lastAt": iso(facts.get("lastPullAt")), "wallets": facts.get("pullWallets", 0),
                 "swaps": facts.get("pullSwaps", 0), "error": facts.get("pullError")},
        "convergence24h": facts.get("convergence24h", 0),
        "finder": {"lastAt": iso(facts.get("finderLastAt")), "totalAdded": facts.get("finderAddedTotal", 0),
                   "lastAdded": facts.get("finderLastAdded", 0), "pools": facts.get("finderPools", 0), "error": facts.get("finderError")},
        "serverTime": iso(now),
    }


def get_copytrade_progress(limit: int = 30) -> Dict:
    """Public — wallets still in "pending" status (seeded, not yet proven
    OR excluded) that have logged at least one paper trade so far, sorted
    by trades-made descending so whichever wallets are closest to crossing
    copytrade_filters.MIN_TRADES_TO_SCORE and graduating onto the real
    leaderboard show first. Lets the public page show the tracked list
    visibly "growing" (trade counts ticking up, running win/loss, running
    P&L) during the long stretch before any wallet has 10 closed trades,
    instead of a flat "no ranked wallets yet" with zero visible progress."""
    docs = list(
        copytrade_wallets_collection.find({
            "status": "pending",
            "stats.trades": {"$gt": 0},
        })
        .sort("stats.trades", -1)
        .limit(limit)
    )
    entries = [{
        "address": d["address"],
        "label": d.get("label"),
        "trades": d.get("stats", {}).get("trades", 0),
        "wins": d.get("stats", {}).get("wins", 0),
        "losses": d.get("stats", {}).get("losses", 0),
        "winRate": d.get("stats", {}).get("winRate", 0.0),
        "totalPnlUsd": d.get("stats", {}).get("totalPnlUsd", 0.0),
        "tradesNeeded": max(0, copytrade_filters.MIN_TRADES_TO_SCORE - d.get("stats", {}).get("trades", 0)),
        "lastSeenAt": d.get("lastSeenAt").isoformat() if d.get("lastSeenAt") else None,
    } for d in docs]
    in_progress_count = copytrade_wallets_collection.count_documents({
        "status": "pending", "stats.trades": {"$gt": 0},
    })
    return {
        "entries": entries,
        "inProgressCount": in_progress_count,
        "minTradesToScore": copytrade_filters.MIN_TRADES_TO_SCORE,
    }


def get_copytrade_leaderboard(limit: int = 50) -> Dict:
    """Public — ranked tracked wallets with at least one closed paper trade,
    best totalPnlUsd first. Wallets still 'pending' filter review or
    'excluded' (wash-trade/bot) never appear here."""
    docs = list(
        copytrade_wallets_collection.find({"status": "active"})
        .sort("stats.totalPnlUsd", -1)
        .limit(limit)
    )
    entries = [{
        "address": d["address"],
        "label": d.get("label"),
        "trades": d.get("stats", {}).get("trades", 0),
        "winRate": d.get("stats", {}).get("winRate", 0.0),
        "totalPnlUsd": d.get("stats", {}).get("totalPnlUsd", 0.0),
        "avgHoldMinutes": d.get("stats", {}).get("avgHoldMinutes", 0.0),
        "lastSeenAt": d.get("lastSeenAt").isoformat() if d.get("lastSeenAt") else None,
    } for d in docs]
    total_tracked = copytrade_wallets_collection.count_documents({})
    total_active = copytrade_wallets_collection.count_documents({"status": "active"})
    total_excluded = copytrade_wallets_collection.count_documents({"status": "excluded"})
    return {
        "entries": entries,
        "walletCount": total_active,
        "trackedCount": total_tracked,
        "excludedCount": total_excluded,
    }


def _public_position(d: Dict) -> Dict:
    return {
        "id": str(d["_id"]),
        "walletAddress": d["walletAddress"],
        "walletLabel": d.get("walletLabel"),
        "tokenSymbol": d.get("tokenSymbol") or "?",
        "tokenMint": d.get("tokenMint"),
        "status": d.get("status"),
        "entryPriceUsd": d.get("entryPriceUsd"),
        "entryAmountUsd": d.get("entryAmountUsd"),
        "entryAt": d.get("entryAt").isoformat() if d.get("entryAt") else None,
        "currentPriceUsd": d.get("currentPriceUsd"),
        "exitPriceUsd": d.get("exitPriceUsd"),
        "exitAt": d.get("exitAt").isoformat() if d.get("exitAt") else None,
        "exitReason": d.get("exitReason"),
        "pnlUsd": d.get("pnlUsd") if d.get("status") == "closed" else (
            ((d.get("currentPriceUsd") or 0) - (d.get("entryPriceUsd") or 0))
            / (d.get("entryPriceUsd") or 1) * (d.get("entryAmountUsd") or 0)
            if d.get("entryPriceUsd") else 0.0
        ),
        "pnlPct": d.get("pnlPct") if d.get("status") == "closed" else (
            (((d.get("currentPriceUsd") or 0) - (d.get("entryPriceUsd") or 0))
             / (d.get("entryPriceUsd") or 1) * 100)
            if d.get("entryPriceUsd") else 0.0
        ),
    }


def get_copytrade_signals(limit: int = 60) -> Dict:
    """Public — most recent paper trades (open or closed), newest first.
    This is the "signals feed" — what the tracked wallets have been doing,
    translated into BUDJU's own simulated buys/sells."""
    docs = list(
        copytrade_positions_collection.find({}).sort("entryAt", -1).limit(limit)
    )
    return {"signals": [_public_position(d) for d in docs]}


def get_copytrade_overview() -> Dict:
    open_count = copytrade_positions_collection.count_documents({"status": "open"})
    closed_count = copytrade_positions_collection.count_documents({"status": "closed"})
    active_wallets = copytrade_wallets_collection.count_documents({"status": "active"})
    # Every wallet seeded so far, regardless of status — this is what a
    # "Tracked Wallets" stat should show. Only counting status="active"
    # here made the overview card read "0" right after the very first
    # Dune seed (every wallet starts "pending" until it earns 10 closed
    # trades), even though 100+ wallets were, in fact, already being
    # watched by the Helius webhook.
    tracked_wallets = copytrade_wallets_collection.count_documents({})
    pipeline = [
        {"$match": {"status": "closed"}},
        {"$group": {"_id": None, "totalPnlUsd": {"$sum": "$pnlUsd"}, "wins": {"$sum": {"$cond": [{"$gt": ["$pnlUsd", 0]}, 1, 0]}}}},
    ]
    agg = list(copytrade_positions_collection.aggregate(pipeline))
    total_pnl = agg[0]["totalPnlUsd"] if agg else 0.0
    wins = agg[0]["wins"] if agg else 0
    return {
        "trackedWallets": tracked_wallets,
        "activeWallets": active_wallets,
        "openPositions": open_count,
        "closedPositions": closed_count,
        "totalPaperPnlUsd": round(total_pnl, 2),
        "overallWinRate": round((wins / closed_count) * 100, 1) if closed_count else 0.0,
    }


# ==========================================
# Dip Report (admin) — see api/dip_report.py
# ==========================================
dip_report_cache_collection = db["dip_report_cache"]
_DIP_CACHE_HOURS = 12        # a coin's price history counts as 'just fetched' for this long
_REPORT_MAX_AGE_HOURS = 96   # the report/scout still use history up to this old (it is a one-year view)


def _fetch_daily_closes(coin_id: str) -> List[float]:
    last_err = None
    for attempt in range(3):
        try:
            data = _coingecko_get(f"/coins/{coin_id}/market_chart?vs_currency=usd&days=365&interval=daily", timeout=20)
            return [float(p[1]) for p in data.get("prices", []) if p and p[1]]
        except Exception as e:
            last_err = e
            time.sleep(3 * (attempt + 1))  # CoinGecko rate limits: back off and retry
    print(f"[dip-report] {coin_id}: {last_err}")
    return []


def _fresh_series(max_age_hours: float = _DIP_CACHE_HOURS) -> Dict[str, List[float]]:
    cutoff = datetime.utcnow() - timedelta(hours=max_age_hours)
    out: Dict[str, List[float]] = {}
    for d in dip_report_cache_collection.find({"_id": {"$regex": "^series:"}, "at": {"$gte": cutoff}}):
        out[d["_id"].split(":", 1)[1]] = d.get("closes") or []
    return out


def fetch_dip_series(code: str, force: bool = False) -> Dict:
    """Fetch + store ONE coin's year of daily closes (one short request, so
    the browser can walk the whole list without any call timing out)."""
    code = (code or "").upper()
    cg = ASSET_CG_IDS.get(code) or resolve_coingecko_id(code)
    if not cg:
        return {"ok": False, "error": "unknown coin"}
    if not force and code in _fresh_series():
        return {"ok": True, "cached": True}
    closes = _fetch_daily_closes(cg)
    if len(closes) < 60:
        return {"ok": False, "error": "no price history"}
    dip_report_cache_collection.replace_one(
        {"_id": f"series:{code}"}, {"_id": f"series:{code}", "at": datetime.utcnow(), "closes": closes}, upsert=True)
    return {"ok": True, "cached": False}


def get_dip_report(force: bool = False) -> Dict:
    """Build the report from the stored series. Also says which coins still
    need fetching (`pending`)."""
    from dip_report import build_report
    codes = set(ASSET_CG_IDS.keys())
    try:
        codes |= {d["code"] for d in coin_config_collection.find({"status": "custom"})}
    except Exception:
        pass
    series = _fresh_series(_REPORT_MAX_AGE_HOURS)
    pending = sorted(codes) if force else sorted(c for c in codes if c not in series)
    report = build_report({c: v for c, v in series.items() if c in codes}, denylist={"ENA", "PEPE", "LUNA", "LUNC"})
    report["pending"] = pending

    # What the bot has really done so far, from the admin ledger.
    try:
        real: Dict[str, Dict] = {}
        for row in trades_collection.aggregate([
            {"$match": {"type": {"$in": ["buy", "sell"]}}},
            {"$group": {"_id": {"coin": "$coin", "t": "$type"}, "n": {"$sum": 1}}},
        ]):
            real.setdefault(row["_id"]["coin"], {"buys": 0, "sells": 0})["buys" if row["_id"]["t"] == "buy" else "sells"] = row["n"]
        for c in report["coins"]:
            c["yourBuys"] = real.get(c["coin"], {}).get("buys", 0)
            c["yourSells"] = real.get(c["coin"], {}).get("sells", 0)
    except Exception as e:
        print(f"[dip-report] ledger error: {e}")
    report["at"] = datetime.utcnow().isoformat() + "Z"
    return report


# ==========================================
# Coin list managed from the admin screen
# ==========================================
# The built-in list stays in code. This collection adds coins ("custom") and
# hides coins from the add-picker ("retired"), so coins can be added or
# dropped without a code change. Backend pricing already works for any coin
# (resolve_coingecko_id); storing the CoinGecko id here pins it exactly.
coin_config_collection = db["coin_config"]


coin_announcements_collection = db["coin_announcements"]


def get_coin_config() -> Dict:
    custom, retired = [], []
    for d in coin_config_collection.find({}):
        if d.get("status") == "retired":
            retired.append(d["code"])
        elif d.get("status") == "custom":
            custom.append({"code": d["code"], "name": d.get("name") or d["code"], "cgId": d.get("cgId")})
    since = datetime.utcnow() - timedelta(days=7)
    recent, seen = [], set()
    for a in coin_announcements_collection.find({"at": {"$gte": since}}).sort("at", -1).limit(60):
        if a["code"] in seen:
            continue                     # the same coin announced twice (double tap) shows once
        seen.add(a["code"])
        recent.append({"code": a["code"], "name": a.get("name") or a["code"]})
        if len(recent) >= 12:
            break
    listed = _swyftx_codes()
    not_listed = []
    if listed is not None:
        not_listed = sorted(c for c in (set(ASSET_CG_IDS) | {x["code"] for x in custom}) if c not in listed and c not in ("LUNC", "LUNA"))
    ranks = {}
    try:
        cdoc = coin_sizing_collection.find_one({"_id": "classes"}) or {}
        ranks = {c: v["rank"] for c, v in (cdoc.get("coins") or {}).items() if isinstance(v, dict) and v.get("rank")}
    except Exception:
        pass
    return {"custom": sorted(custom, key=lambda c: c["code"]), "retired": sorted(retired), "recent": recent, "notOnSwyftx": not_listed, "ranks": ranks}


def search_coins(query: str) -> Dict:
    q = (query or "").strip()
    if len(q) < 2:
        return {"results": []}
    from urllib.parse import quote
    try:
        data = _coingecko_get(f"/search?query={quote(q)}", timeout=15)
    except Exception as e:
        return {"results": [], "error": str(e)}
    out = []
    for c in (data.get("coins") or [])[:8]:
        out.append({"id": c.get("id"), "code": str(c.get("symbol", "")).upper(),
                    "name": c.get("name"), "rank": c.get("market_cap_rank")})
    return {"results": out}


def _trusted_cg_ids() -> set:
    """CoinGecko ids we already got FROM CoinGecko (Scout candidates, resolved
    wallet coins) — safe to accept even if the price check is rate limited."""
    ids = set()
    try:
        doc = dip_report_cache_collection.find_one({"_id": "scout:candidates:v2"}) or {}
        ids |= {c["id"] for c in doc.get("cands", [])}
        ids |= {d["cgId"] for d in dynamic_coin_registry_collection.find({"cgId": {"$ne": None}}, {"cgId": 1})}
    except Exception:
        pass
    return ids


def _verify_cg_ids(ids: List[str]) -> set:
    """ids CoinGecko confirms have a price. Retries when rate limited; if it
    stays busy, falls back to ids we already know came from CoinGecko."""
    ids = [i for i in ids if i]
    for attempt in range(3):
        try:
            px = _coingecko_get("/simple/price?ids=" + ",".join(ids) + "&vs_currencies=usd", timeout=15)
            return {i for i in ids if (px.get(i) or {}).get("usd")}
        except Exception:
            time.sleep(3 * (attempt + 1))
    return set(ids) & _trusted_cg_ids()


def manage_coins_bulk(coins: List[Dict]) -> Dict:
    """Add several coins at once: ONE price check, ONE Telegram announcement."""
    coins = (coins or [])[:40]
    ok_ids = _verify_cg_ids([str(c.get("cgId", "")).lower() for c in coins])
    added, errors = [], []
    for c in coins:
        if str(c.get("cgId", "")).lower() not in ok_ids:
            errors.append({"code": c.get("code"), "error": "CoinGecko could not confirm this coin (busy or no price) — try again in a minute"})
            continue
        r = manage_coin("add", c.get("code", ""), c.get("cgId", ""), c.get("name", ""), announce=False, verify=False)
        if r.get("error"):
            errors.append({"code": c.get("code"), "error": r["error"]})
        elif r.get("_new"):
            added.append(c)
    if added:
        try:
            import tg_notify
            names = ", ".join(f"{c['code']}" for c in added)
            tg_notify.send(f"🪙 <b>BUDJU now trades {len(added)} new coin{'s' if len(added) != 1 else ''}</b>\n{names}")
        except Exception as e:
            print(f"[coins] bulk announce error: {e}")
    return {"ok": True, "added": [c["code"] for c in added], "errors": errors, **get_coin_config()}


def manage_coin(action: str, code: str, cg_id: str = "", name: str = "", announce: bool = True, verify: bool = True) -> Dict:
    import re
    code = (code or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{2,12}", code):
        return {"error": "Bad coin code"}
    if action == "add":
        cg_id = (cg_id or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9\-]{2,80}", cg_id):
            return {"error": "Bad CoinGecko id"}
        existed = bool(coin_config_collection.find_one({"_id": code, "status": "custom"}))
        listed = _swyftx_codes()
        if listed is None:
            return {"error": "Couldn't check Swyftx's coin list just now — try again in a minute"}
        if code not in listed:
            return {"error": f"{code} is not listed on Swyftx, so the bot could not trade it"}
        if verify and cg_id not in _verify_cg_ids([cg_id]):
            return {"error": "CoinGecko couldn't confirm that coin (busy or no price) — try again in a minute"}
        coin_config_collection.update_one(
            {"_id": code},
            {"$set": {"code": code, "status": "custom", "cgId": cg_id, "name": (name or code)[:40], "at": datetime.utcnow()}},
            upsert=True,
        )
        dynamic_coin_registry_collection.update_one(
            {"code": code}, {"$set": {"cgId": cg_id, "resolvedAt": datetime.utcnow()}}, upsert=True)
        if not existed:
            coin_announcements_collection.update_one(
                {"code": code}, {"$set": {"code": code, "name": (name or code)[:40], "at": datetime.utcnow()}}, upsert=True)
            try:
                import tg_notify
                if announce:
                    tg_notify.send(f"🪙 <b>BUDJU now trades {code}</b>\n{(name or code)[:40]} has been added to the auto-trader coin list.")
            except Exception as e:
                print(f"[coins] announce error: {e}")
        return {"ok": True, "_new": not existed, **get_coin_config()}
    if action == "retire":
        existing = coin_config_collection.find_one({"_id": code}) or {}
        coin_config_collection.update_one(
            {"_id": code},
            {"$set": {"code": code, "status": "retired", "cgId": existing.get("cgId"), "name": existing.get("name"), "at": datetime.utcnow()}},
            upsert=True,
        )
        return {"ok": True, **get_coin_config()}
    if action == "restore":
        existing = coin_config_collection.find_one({"_id": code}) or {}
        if existing.get("cgId"):
            coin_config_collection.update_one({"_id": code}, {"$set": {"status": "custom"}})
        else:
            coin_config_collection.delete_one({"_id": code})
        return {"ok": True, **get_coin_config()}
    return {"error": "Unknown action"}


# ==========================================
# Coin scout (admin): review tracked coins + test new candidates
# ==========================================
_swyftx_codes_cache: Dict = {"at": 0.0, "codes": None}


def _swyftx_codes() -> Optional[set]:
    """Codes Swyftx lists (public endpoint), cached 6 hours. None if we couldn't check."""
    if _swyftx_codes_cache["codes"] and time.time() - _swyftx_codes_cache["at"] < 6 * 3600:
        return _swyftx_codes_cache["codes"]
    codes = _swyftx_codes_fetch()
    if codes:
        _swyftx_codes_cache.update({"at": time.time(), "codes": codes})
        return codes
    return _swyftx_codes_cache["codes"]      # keep the last good list if the fetch failed


def _swyftx_codes_fetch() -> Optional[set]:
    """Codes Swyftx really lets us trade. The admin's own authenticated asset list is the truth
    (it is the same list orders resolve against); the public list is only a fallback."""
    try:
        client = _get_user_swyftx_client(ADMIN_WALLETS[0])
        codes = set((client.get_code_to_id_map() or {}).keys())
        if codes:
            return codes
    except Exception as e:
        print(f"[scout] swyftx authed list error: {e}")
    try:
        req = Request("https://api.swyftx.com.au/markets/assets/", headers={"Accept": "application/json"})
        with urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        codes = {str(a.get("code", "")).upper() for a in data if isinstance(a, dict)}
        return codes or None
    except Exception as e:
        print(f"[scout] swyftx list error: {e}")
        return None


def retire_unlisted_coins() -> List[str]:
    """Retire every coin (added or built-in) that Swyftx does not list, so the bot never looks at it again.
    A suspiciously short list (a failed/partial fetch) is ignored so a hiccup can never retire real coins."""
    sw = _swyftx_codes()
    if not sw or len(sw) < 100:
        return []
    retired = {d.get("code") or d.get("_id") for d in coin_config_collection.find({"status": "retired"})}
    out = []
    custom = {d.get("code") or d.get("_id"): d for d in coin_config_collection.find({"status": "custom"})}
    for c in sorted(set(ASSET_CG_IDS) | set(custom)):
        if c in sw or c in ("LUNC", "LUNA") or c in retired:
            continue
        base = custom.get(c) or {}
        coin_config_collection.update_one(
            {"_id": c},
            {"$set": {"code": c, "status": "retired", "cgId": base.get("cgId") or ASSET_CG_IDS.get(c), "name": base.get("name"), "at": datetime.utcnow()}},
            upsert=True)
        out.append(c)
    return out


def retired_coin_codes() -> set:
    return {d.get("code") or d.get("_id") for d in coin_config_collection.find({"status": "retired"})}


def fetch_scout_series(cg_id: str) -> Dict:
    import re
    cg_id = (cg_id or "").lower()
    if not re.fullmatch(r"[a-z0-9\-]{2,80}", cg_id):
        return {"ok": False, "error": "bad id"}
    key = f"series:cg:{cg_id}"
    cutoff = datetime.utcnow() - timedelta(hours=_DIP_CACHE_HOURS)
    if dip_report_cache_collection.find_one({"_id": key, "at": {"$gte": cutoff}}, {"_id": 1}):
        return {"ok": True, "cached": True}
    closes = _fetch_daily_closes(cg_id)
    if len(closes) < 120:
        return {"ok": False, "error": "not enough history"}
    dip_report_cache_collection.replace_one({"_id": key}, {"_id": key, "at": datetime.utcnow(), "closes": closes}, upsert=True)
    return {"ok": True, "cached": False}


def get_scout() -> Dict:
    from dip_report import build_report
    from scout import filter_candidates, review_tracked
    # 1) Review of coins we already track (from stored Dip Report series)
    base = get_dip_report()
    review = review_tracked(base["coins"])
    retired_now = []
    try:
        retired_now = retire_unlisted_coins()
    except Exception as e:
        print(f"[scout] retire unlisted error: {e}")
    sw_count = len(_swyftx_codes() or [])

    # 2) Candidate list (cached 24h)
    cand_doc = dip_report_cache_collection.find_one({"_id": "scout:candidates:v2"})
    if cand_doc and cand_doc.get("swyftxChecked") and (datetime.utcnow() - cand_doc["at"]) < timedelta(hours=24):
        cands, swyftx_checked = cand_doc["cands"], True
    else:
        markets, last_err = None, None
        for attempt in range(3):
            try:
                markets = _coingecko_get("/coins/markets?vs_currency=usd&order=market_cap_desc&per_page=250&page=1&price_change_percentage=24h", timeout=25)
                break
            except Exception as e:
                last_err = e
                time.sleep(4 * (attempt + 1))  # rate limited: wait and retry
        if markets is None:
            return {"review": review, "candidates": [], "results": [], "pending": [],
                    "error": f"CoinGecko is busy ({last_err}). Tap Refresh in a minute."}
        tracked_codes = set(ASSET_CG_IDS.keys()) | {d["code"] for d in coin_config_collection.find({"status": "custom"})}
        tracked_codes |= {d["code"] for d in coin_config_collection.find({"status": "retired"})}
        tracked_ids = set(ASSET_CG_IDS.values())
        sw = _swyftx_codes()
        if sw is None:
            return {"review": review, "candidates": [], "results": [], "pending": [],
                    "error": "Couldn't check Swyftx's coin list just now. Tap Refresh in a minute."}
        cands = filter_candidates(markets, tracked_codes, tracked_ids, sw)
        swyftx_checked = sw is not None
        dip_report_cache_collection.replace_one(
            {"_id": "scout:candidates:v2"},
            {"_id": "scout:candidates:v2", "at": datetime.utcnow(), "cands": cands, "swyftxChecked": swyftx_checked}, upsert=True)

    # 3) Simulate every candidate that has stored history
    fresh = _fresh_series(_REPORT_MAX_AGE_HOURS)
    series = {c["id"]: fresh[f"cg:{c['id']}"] for c in cands if f"cg:{c['id']}" in fresh}
    rep = build_report(series)
    by_id = {c["id"]: c for c in cands}
    results = []
    already = set(ASSET_CG_IDS) | {d["code"] for d in coin_config_collection.find({"status": {"$in": ["custom", "retired"]}})}
    for r in rep["coins"]:
        meta = by_id.get(r["coin"], {})
        if meta.get("code") in already:
            continue            # added since the candidate list was cached
        if r["buys"] < 5 or r["advice"].startswith(("Careful", "Quiet")) or r["perBuy"] <= 0:
            continue
        results.append({**r, "id": r["coin"], "code": meta.get("code"), "name": meta.get("name"), "rank": meta.get("rank")})
    pending = [c["id"] for c in cands if f"cg:{c['id']}" not in fresh]
    return {"review": review, "candidates": cands, "results": results[:15], "pending": pending,
            "swyftxChecked": swyftx_checked, "tested": len(series),
            "swyftxCount": sw_count, "retiredNow": retired_now}


def get_wallet_coin_suggestions() -> Dict:
    """Admin: coins connected wallets hold that the bot doesn't trade yet."""
    from scout import wallet_coin_suggestions
    agg = get_community_aggregate_holdings()
    tracked = set(ASSET_CG_IDS.keys()) | {d["code"] for d in coin_config_collection.find({"status": {"$in": ["custom", "retired"]}})}
    tracked |= {"ENA", "PEPE", "LUNA", "LUNC"}
    codes = sorted({c for w in agg["perWallet"] for c in (w.get("holdings") or {})
                    if c not in ("AUD", "USD", "USDC", "USDT") and c not in tracked})
    prices = get_prices_for_coins(codes) if codes else {}
    rows = wallet_coin_suggestions(agg["perWallet"], tracked, prices)
    # Pin each coin to its CoinGecko id (and size it) so Add is exact.
    ids = {}
    for r in rows:
        cg = resolve_coingecko_id(r["code"])
        if cg:
            ids[r["code"]] = cg
    mcaps = {}
    if ids:
        try:
            mk = _coingecko_get("/coins/markets?vs_currency=usd&ids=" + ",".join(ids.values()) + "&per_page=100", timeout=20)
            by_id = {m["id"]: m for m in mk}
            for code, cg in ids.items():
                mcaps[code] = (by_id.get(cg) or {}).get("market_cap")
                r = next(x for x in rows if x["code"] == code)
                r["name"] = (by_id.get(cg) or {}).get("name") or code
        except Exception as e:
            print(f"[wallet-coins] market lookup: {e}")
    rows = [dict(r, cgId=ids[r["code"]], name=r.get("name") or r["code"],
                 small=bool(mcaps.get(r["code"]) is not None and mcaps[r["code"]] < 100_000_000))
            for r in rows if r["code"] in ids]
    return {"suggestions": rows, "wallets": agg["activeWallets"], "errored": agg["erroredWallets"]}


# ==========================================
# Coin classes + position sizing (admin-controlled; ships OFF)
# ==========================================
coin_sizing_collection = db["coin_sizing"]
DEFAULT_SIZING = {"enabled": False, "capUsd": 100.0}


def get_sizing_settings() -> Dict:
    d = coin_sizing_collection.find_one({"_id": "settings"}) or {}
    return {"enabled": bool(d.get("enabled", False)), "capUsd": float(d.get("capUsd", DEFAULT_SIZING["capUsd"]))}


def save_sizing_settings(enabled=None, cap_usd=None) -> Dict:
    upd = {}
    if enabled is not None:
        upd["enabled"] = bool(enabled)
    if cap_usd is not None:
        cap = float(cap_usd)
        if cap < 0 or cap > 1_000_000:
            raise ValueError("cap out of range")
        upd["capUsd"] = cap
    if upd:
        coin_sizing_collection.update_one({"_id": "settings"}, {"$set": upd}, upsert=True)
    return get_sizing_settings()


def refresh_coin_classes(force: bool = False) -> Dict:
    """Market cap + volume for every traded coin (ONE CoinGecko call), turned
    into classes. Refreshed at most every 20h unless forced."""
    from coin_sizing import classify
    doc = coin_sizing_collection.find_one({"_id": "classes"}) or {}
    has_ranks = any(isinstance(v, dict) and "rank" in v for v in (doc.get("coins") or {}).values())
    if not force and has_ranks and doc.get("at") and (datetime.utcnow() - doc["at"]) < timedelta(hours=20):
        return doc.get("coins", {})
    ids = dict(ASSET_CG_IDS)
    try:
        ids.update({d["code"]: d["cgId"] for d in coin_config_collection.find({"status": "custom"}) if d.get("cgId")})
        # every coin any wallet has ever held (so the Holdings groups can rank them too)
        for d in dynamic_coin_registry_collection.find({"cgId": {"$ne": None}}, {"code": 1, "cgId": 1}).limit(150):
            ids.setdefault(d["code"], d["cgId"])
    except Exception:
        pass
    careful = set()
    try:
        careful = {c["coin"] for c in get_dip_report()["coins"] if str(c.get("advice", "")).startswith("Careful")}
    except Exception:
        pass
    by_id = {}
    for attempt in range(3):
        try:
            mk = _coingecko_get("/coins/markets?vs_currency=usd&per_page=250&ids=" + ",".join(sorted(set(ids.values()))), timeout=25)
            by_id = {m["id"]: m for m in mk}
            break
        except Exception as e:
            print(f"[sizing] markets error: {e}")
            time.sleep(3 * (attempt + 1))
    if not by_id:
        return doc.get("coins", {})            # keep last good data
    coins = {}
    for code, cg in ids.items():
        m = by_id.get(cg)
        if m:
            coins[code] = {**classify(m.get("market_cap"), m.get("total_volume"), code in careful), "rank": m.get("market_cap_rank")}
    coin_sizing_collection.replace_one({"_id": "classes"}, {"_id": "classes", "at": datetime.utcnow(), "coins": coins}, upsert=True)
    return coins


def get_sizing_runtime() -> Optional[Dict]:
    """What the trading cron needs: settings + stored classes. Never fetches."""
    st = get_sizing_settings()
    if not st["enabled"]:
        return None
    doc = coin_sizing_collection.find_one({"_id": "classes"}) or {}
    return {"enabled": True, "capUsd": st["capUsd"], "classes": doc.get("coins", {})}


def get_sizing_preview(admin_wallet: str) -> Dict:
    """Settings + what the admin wallet would do per coin right now."""
    st = get_sizing_settings()
    classes = refresh_coin_classes()
    state = get_trader_state()
    assigned = sorted(c for c, t in (state.get("autoTierAssignments") or {}).items() if t)
    held = {}
    try:
        held = _get_user_swyftx_client(admin_wallet).get_holdings()
    except Exception as e:
        print(f"[sizing] holdings error: {e}")
    prices = get_prices_for_coins(assigned) if assigned else {}
    rows = []
    for code in assigned:
        info = classes.get(code) or {}
        held_usd = float(held.get(code, 0.0)) * float(prices.get(code, 0.0))
        cap = st["capUsd"]
        rows.append({"coin": code, "cls": info.get("cls", "?"), "mult": info.get("mult"), "thin": info.get("thin", False),
                     "careful": info.get("careful", False), "heldUsd": round(held_usd, 2),
                     "roomUsd": round(max(0.0, cap - held_usd), 2) if cap else None})
    return {"settings": st, "rows": rows}


def get_health_check(admin_wallet: str) -> Dict:
    """Admin: time each thing the Trade page depends on, so 'it is slow' turns
    into 'THIS is slow'."""
    import traceback
    out: Dict = {}

    def timed(name, fn):
        t = time.time()
        try:
            res = fn()
            out[name] = {"ok": True, "seconds": round(time.time() - t, 2), "detail": res}
        except Exception as e:
            out[name] = {"ok": False, "seconds": round(time.time() - t, 2), "error": f"{type(e).__name__}: {str(e)[:160]}"}

    timed("database", lambda: client.admin.command("ping") and "ok")
    timed("coingecko", lambda: list(_coingecko_get("/ping", timeout=10).keys()))
    timed("adminSwyftx", lambda: f"{len(_get_user_swyftx_client(admin_wallet).get_holdings())} coins held")
    def master_key():
        key = os.getenv("SWYFTX_API_KEY", "")
        if not key:
            raise ValueError("SWYFTX_API_KEY is not set on the server")
        return f"{len(SwyftxClient(key).get_holdings())} coins held"
    timed("masterSwyftxKey", master_key)
    timed("prices", lambda: f"{len(get_prices_for_coins(['BTC', 'ETH', 'SOL']))} prices")

    def board():
        lb = refresh_leaderboard_cache()      # also stores the fresh result, so running the check updates what the Trade page shows
        tm = lb.get("timings", {})
        return (f"{len(lb.get('entries', []))} wallets, {lb.get('erroredWallets', 0)} errored · "
                f"wallets {tm.get('wallets')}s, prices {tm.get('prices')}s ({tm.get('coinsPriced')} coins), "
                f"AUD rate {tm.get('audRate')}s, changes {tm.get('changes')}s")
    timed("leaderboard", board)
    out["wallets"] = user_exchange_keys_collection.count_documents({"encryptedApiKey": {"$exists": True}})
    out["hasCoinGeckoKey"] = bool(COINGECKO_API_KEY)
    return out


# ==========================================
# Offload preview (admin, READ-ONLY): what every wallet would sell/buy at X%
# ==========================================
_offload_snap: Dict = {"at": 0.0, "data": None}


def _wallet_holdings_snapshot(fresh: bool = False) -> List[Dict]:
    if not fresh and _offload_snap["data"] is not None and time.time() - _offload_snap["at"] < 120:
        return _offload_snap["data"]
    agg = get_community_aggregate_holdings()
    _offload_snap.update({"at": time.time(), "data": agg["perWallet"]})
    return agg["perWallet"]


def get_offload_preview(bad=None, targets=None, fresh: bool = False) -> Dict:
    from offload import plan_wallet
    rep = get_dip_report()
    coins = rep.get("coins", [])
    default_bad = [c["coin"] for c in coins if str(c.get("advice", "")).startswith("Careful") and not c.get("denied")]
    default_targets = [c["coin"] for c in coins if c.get("focus") and not c.get("denied")]
    bad = [c for c in (bad if bad is not None else default_bad)]
    targets = [c for c in (targets if targets is not None else default_targets) if c not in bad]

    per_wallet = _wallet_holdings_snapshot(fresh)
    universe = sorted(set(bad) | set(targets))
    prices = get_prices_for_coins(universe) if universe else {}

    # Average buy price per wallet/coin in two bulk queries (not one per coin)
    wallets = [w["walletAddress"] for w in per_wallet]
    avg: Dict[str, Dict[str, float]] = {w: {} for w in wallets}
    try:
        for r in user_trades_collection.aggregate([
            {"$match": {"walletAddress": {"$in": wallets}, "coin": {"$in": bad}, "side": "buy"}},
            {"$group": {"_id": {"w": "$walletAddress", "c": "$coin"},
                        "spent": {"$sum": {"$multiply": ["$quantity", "$price"]}}, "qty": {"$sum": "$quantity"}}},
        ]):
            if r["qty"] > 0:
                avg.setdefault(r["_id"]["w"], {})[r["_id"]["c"]] = r["spent"] / r["qty"]
        admin_avg = {}
        for r in trades_collection.aggregate([
            {"$match": {"type": "buy", "coin": {"$in": bad}}},
            {"$group": {"_id": "$coin", "spent": {"$sum": {"$multiply": ["$amount", "$price"]}}, "qty": {"$sum": "$amount"}}},
        ]):
            if r["qty"] > 0:
                admin_avg[r["_id"]] = r["spent"] / r["qty"]
        for w in wallets:
            if w in ADMIN_WALLETS:
                avg[w] = {**avg.get(w, {}), **admin_avg}
    except Exception as e:
        print(f"[offload] avg cost error: {e}")

    sizing = get_sizing_settings()
    cap = sizing["capUsd"] if sizing["enabled"] else 0.0

    out_wallets = []
    totals = {"50": {"sell": 0.0, "buy": 0.0, "pnl": 0.0}, "75": {"sell": 0.0, "buy": 0.0, "pnl": 0.0}}
    for w in per_wallet:
        addr = w["walletAddress"]
        hold = w.get("holdings") or {}
        scen = {}
        for pct in (50, 75):
            plan = plan_wallet(hold, prices, avg.get(addr, {}), bad, targets, pct, cap)
            scen[str(pct)] = plan
            t = totals[str(pct)]
            t["sell"] += plan["sellTotal"]
            t["buy"] += plan["spent"]
            t["pnl"] += plan["pnlTotal"] or 0.0
        out_wallets.append({
            "wallet": addr, "short": _short_wallet(addr), "isAdmin": addr in ADMIN_WALLETS,
            "usdc": round(float(hold.get("USDC", 0.0)), 2), "scenarios": scen,
        })
    out_wallets.sort(key=lambda x: -x["scenarios"]["50"]["sellTotal"])
    return {
        "bad": bad, "targets": targets, "capUsd": cap, "wallets": out_wallets,
        "totals": {k: {kk: round(vv, 2) for kk, vv in v.items()} for k, v in totals.items()},
        "defaults": {"bad": default_bad, "targets": default_targets},
    }


# ==========================================
# Trading permission (one-time agreement) + trade export
# ==========================================
trading_permissions_collection = db["trading_permissions"]
PERMISSION_VERSION = 1


def get_trading_permission(wallet: str) -> Dict:
    d = trading_permissions_collection.find_one({"_id": wallet}) or {}
    return {"agreed": bool(d.get("version") == PERMISSION_VERSION), "version": PERMISSION_VERSION,
            "at": d["at"].isoformat() + "Z" if d.get("at") else None}


def record_trading_permission(wallet: str) -> Dict:
    trading_permissions_collection.update_one(
        {"_id": wallet}, {"$set": {"walletAddress": wallet, "version": PERMISSION_VERSION, "at": datetime.utcnow()}}, upsert=True)
    return get_trading_permission(wallet)


def get_trade_export_csv(wallet: str) -> str:
    from trade_export import normalise, rows_to_csv
    if wallet in ADMIN_WALLETS:
        docs = list(trades_collection.find({"type": {"$in": ["buy", "sell"]}}).sort("timestamp", 1))
        rows = normalise(docs, admin_ledger=True)
        seen = {r["orderId"] for r in rows if r["orderId"]}
        extra = [d for d in user_trades_collection.find({"walletAddress": wallet}).sort("timestamp", 1) if d.get("orderId") not in seen]
        rows = sorted(rows + normalise(extra), key=lambda r: r["date"])
    else:
        rows = normalise(user_trades_collection.find({"walletAddress": wallet}).sort("timestamp", 1))
    return rows_to_csv(rows)


def get_weekly_trade_stats() -> Dict:
    since = datetime.utcnow() - timedelta(days=7)
    buys = sells = 0
    bought = sold = 0.0
    coins: Dict[str, int] = {}
    wallets = set()
    for d in user_trades_collection.find({"timestamp": {"$gte": since}}):
        v = float(d.get("quantity") or 0) * float(d.get("price") or 0)
        wallets.add(d.get("walletAddress"))
        coins[d.get("coin")] = coins.get(d.get("coin"), 0) + 1
        if d.get("side") == "buy":
            buys += 1; bought += v
        elif d.get("side") == "sell":
            sells += 1; sold += v
    for d in trades_collection.find({"timestamp": {"$gte": since}, "type": {"$in": ["buy", "sell"]}}):
        v = float(d.get("amount") or 0) * float(d.get("price") or 0)
        coins[d.get("coin")] = coins.get(d.get("coin"), 0) + 1
        if ADMIN_WALLETS:
            wallets.add(ADMIN_WALLETS[0])
        if d.get("type") == "buy":
            buys += 1; bought += v
        else:
            sells += 1; sold += v
    top = sorted(((c, n) for c, n in coins.items() if c), key=lambda x: -x[1])[:5]
    return {"buys": buys, "sells": sells, "boughtUsd": bought, "soldUsd": sold, "topCoins": top, "wallets": len(wallets)}


# ==========================================
# Signals: convergence + backup wallet puller helpers
# ==========================================
def count_copytrade_buyers(mint: str, hours: int = 6) -> int:
    """Distinct wallets that BOUGHT this token within the window, by when the swap happened on-chain
    (not when we first saw it, which could be much later for a backup-pulled swap)."""
    since_ts = time.time() - hours * 3600
    return len(copytrade_events_collection.distinct("walletAddress", {"tokenMint": mint, "side": "buy", "blockTime": {"$gte": since_ts}}))


def set_copytrade_event_convergence(signature: str, n: int) -> None:
    try:
        copytrade_events_collection.update_one({"signature": signature}, {"$set": {"convergence": int(n)}})
    except Exception as e:
        print(f"[copytrade] convergence save error: {e}")


def claim_convergence_alert(mint: str, hours: int = 6) -> bool:
    """True the first time a token's convergence is reported within the window (atomic, so concurrent
    deliveries can't both send)."""
    now = datetime.utcnow()
    since = now - timedelta(hours=hours)
    try:
        r = copytrade_state_collection.update_one(
            {"_id": COPYTRADE_STATE_ID, f"convergence.{mint}": {"$not": {"$gte": since}}},
            {"$set": {f"convergence.{mint}": now}},
        )
        return r.modified_count == 1
    except Exception:
        return False


DORMANT_AFTER_S = 14 * 86400      # no swap for 14 days = dormant
DORMANT_RECHECK_S = 3 * 86400     # dormant wallets are looked at every 3 days, not every hour


def get_wallets_for_pull(n: int) -> List[str]:
    """The n tracked wallets due for a check: active ones whose last check is oldest first; dormant ones
    only once their longer re-check time has passed."""
    now = datetime.utcnow()
    due = []
    for d in copytrade_wallets_collection.find({"status": {"$ne": "excluded"}}, {"address": 1, "lastPulledAt": 1, "lastSwapTs": 1}):
        last_pull = d.get("lastPulledAt") or datetime(2000, 1, 1)
        last_swap = d.get("lastSwapTs")
        dormant = last_swap is not None and (time.time() - float(last_swap)) > DORMANT_AFTER_S
        if dormant and (now - last_pull).total_seconds() < DORMANT_RECHECK_S:
            continue
        due.append((last_pull, d["address"]))
    due.sort()
    return [a for _, a in due[:n]]


def mark_wallets_pulled(addresses: List[str], latest_swap_ts: Optional[Dict[str, float]] = None) -> None:
    if not addresses:
        return
    try:
        copytrade_wallets_collection.update_many({"address": {"$in": addresses}}, {"$set": {"lastPulledAt": datetime.utcnow()}})
        for addr, ts in (latest_swap_ts or {}).items():
            copytrade_wallets_collection.update_one({"address": addr}, {"$set": {"lastSwapTs": float(ts or 0)}})
    except Exception as e:
        print(f"[copytrade] mark pulled error: {e}")


# ==========================================
# Scorecard (admin): is the bot beating "just buy and hold"?
# ==========================================
def _ledger_rows(scope: str = "all") -> List[Dict]:
    rows = []
    for d in trades_collection.find({"type": {"$in": ["buy", "sell"]}}, {"coin": 1, "type": 1, "amount": 1, "price": 1, "timestamp": 1}):
        rows.append({"coin": d.get("coin"), "side": d.get("type"), "qty": d.get("amount"), "price": d.get("price"), "ts": d.get("timestamp"), "w": "admin"})
    if scope == "all":
        for d in user_trades_collection.find({}, {"coin": 1, "side": 1, "quantity": 1, "price": 1, "timestamp": 1, "walletAddress": 1}):
            rows.append({"coin": d.get("coin"), "side": d.get("side"), "qty": d.get("quantity"), "price": d.get("price"), "ts": d.get("timestamp"), "w": d.get("walletAddress")})
    return rows


def get_scorecard(scope: str = "all", wallet: Optional[str] = None) -> Dict:
    """scope "all": the admin account plus every other wallet's bot trades; "mine": the admin account only."""
    from scorecard import coin_scorecard
    rows = _ledger_rows(scope)
    wallets = len({r["w"] for r in rows})
    codes = sorted({r["coin"] for r in rows if r.get("coin")})
    prices = get_prices_for_coins(codes) if codes else {}
    result = coin_scorecard(rows, prices)
    result["scope"] = scope
    result["wallets"] = wallets
    result["trades"] = len(rows)
    return result


def digest_details(coins: List[str], pool_holdings: Dict[str, float], wallet_holdings: List[Dict[str, float]], prices: Dict[str, float], fresh: bool = False) -> Dict:
    """Extra facts for the Telegram trade message. "Pool" = every connected wallet combined, the same figure the Home screen shows
    (from the leaderboard snapshot). Falls back to this run's wallets if the snapshot isn't available."""
    from scorecard import coin_scorecard
    pool = None
    try:
        pool = get_live_leaderboard_cached(fresh=fresh)      # fresh=True re-reads every wallet, so the figures include the buys just made
    except Exception as e:
        print(f"[digest] leaderboard snapshot unavailable: {e}")
        if fresh:
            try:
                pool = get_live_leaderboard_cached()           # fall back to the last snapshot rather than none
            except Exception:
                pool = None
    totals = {c.get("code"): c for c in ((pool or {}).get("coinTotals") or [])}
    wallets_n = int((pool or {}).get("walletCount") or len(wallet_holdings))
    if pool and pool.get("combinedValue") is not None:
        pool_balance = float(pool["combinedValue"])
    else:
        try:
            aud = float(get_aud_to_usd_rate() or 0)
        except Exception:
            aud = 0.0
        pool_balance = 0.0
        for h in wallet_holdings:
            for code, q in (h or {}).items():
                pool_balance += q if code in ("USDC", "USD", "USDT") else q * aud if code == "AUD" else q * float(prices.get(code) or 0)

    rows = _ledger_rows("all")
    sc = {c["coin"]: c for c in coin_scorecard(rows, prices)["coins"]}
    out = {"poolBalance": round(pool_balance, 2), "walletCount": wallets_n, "coins": {}}
    for coin in coins:
        px = float(prices.get(coin) or 0)
        t = totals.get(coin)
        all_q = float(t["balance"]) if t else sum(h.get(coin, 0.0) for h in wallet_holdings)
        all_usd = float(t["usdValue"]) if t else all_q * px
        holders = int(t["holders"]) if t else sum(1 for h in wallet_holdings if h.get(coin, 0.0) * px >= 1.0)
        admin_q = (pool_holdings or {}).get(coin, 0.0)
        c = sc.get(coin) or {}
        out["coins"][coin] = {
            "allQty": all_q, "allUsd": round(all_usd, 2), "holders": holders,
            "adminQty": admin_q, "adminUsd": round(admin_q * px, 2),
            "buys": c.get("buys", 0), "sells": c.get("sells", 0), "pnl": c.get("botPnl"), "spent": c.get("spent"),
        }
    return out


def get_strategy_lab(fee_pct: float = 0.5) -> Dict:
    """Replay the bot's rules (and alternatives) on the stored year of daily prices. Read-only."""
    from strategy_lab import run_lab
    fee = max(0.0, min(3.0, float(fee_pct))) / 100.0
    stored = _fresh_series(_REPORT_MAX_AGE_HOURS)
    tradable = set(ASSET_CG_IDS.keys())
    try:
        tradable |= {d["code"] for d in coin_config_collection.find({"status": "custom"})}
    except Exception:
        pass
    series = {c: v for c, v in stored.items() if c in tradable and c not in ("ENA", "PEPE", "LUNA", "LUNC")}
    out = run_lab(series, fee)
    out["feePct"] = round(fee * 100, 2)
    return out


def _lab_series() -> Dict[str, List[float]]:
    stored = _fresh_series(_REPORT_MAX_AGE_HOURS)
    tradable = set(ASSET_CG_IDS.keys())
    try:
        tradable |= {d["code"] for d in coin_config_collection.find({"status": "custom"})}
        tradable -= {d["code"] for d in coin_config_collection.find({"status": "retired"})}
    except Exception:
        pass
    return {c: v for c, v in stored.items() if c in tradable and c not in ("ENA", "PEPE", "LUNA", "LUNC")}


market_mood_log_collection = db["market_mood_log"]
_MOOD_CACHE = {"at": 0.0, "data": None}
_FEAR_GREED_CACHE = {"at": 0.0, "value": None}


def _fear_greed_value() -> Optional[int]:
    """Fear & Greed index (0-100) from alternative.me — cached 6 hours; None if the site can't be reached."""
    now = time.time()
    if _FEAR_GREED_CACHE["value"] is not None and now - _FEAR_GREED_CACHE["at"] < 6 * 3600:
        return _FEAR_GREED_CACHE["value"]
    try:
        req = Request("https://api.alternative.me/fng/?limit=1", headers={"Accept": "application/json"})
        with urlopen(req, timeout=5) as resp:
            value = int(json.loads(resp.read().decode())["data"][0]["value"])
        _FEAR_GREED_CACHE.update({"at": now, "value": value})
        return value
    except Exception as e:
        print(f"[mood] fear & greed unavailable: {e}")
        return _FEAR_GREED_CACHE["value"]      # an older reading is better than none


leverage_log_collection = db["leverage_log"]
_LEVERAGE_CACHE: Dict = {"at": 0.0, "data": None}


def _fetch_hyperliquid_ctxs():
    """Hyperliquid's public market snapshot (no key). One call, weight 20. None on any problem."""
    try:
        req = Request("https://api.hyperliquid.xyz/info", data=json.dumps({"type": "metaAndAssetCtxs"}).encode(),
                      headers={"Content-Type": "application/json", "Accept": "application/json"}, method="POST")
        with urlopen(req, timeout=6) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        print(f"[leverage] Hyperliquid unavailable: {type(e).__name__}: {e}")
        return None


def get_leverage_check() -> Dict:
    """Leverage check for the market mood chip: funding and open interest for BTC, ETH, SOL from Hyperliquid, compared with a reading
    about 24 hours ago that we keep ourselves. Cached 10 minutes, so Hyperliquid is called at most a few times an hour no matter how
    many people look. Fails soft: {"signal": "unknown"} and the chip simply omits it."""
    from leverage_check import parse, assess, CORE
    now = time.time()
    if _LEVERAGE_CACHE["data"] is not None and now - _LEVERAGE_CACHE["at"] < 600:
        return _LEVERAGE_CACHE["data"]
    parsed = parse(_fetch_hyperliquid_ctxs())
    core = {c: parsed[c] for c in CORE if c in parsed}
    if not core:
        return _LEVERAGE_CACHE["data"] or {"signal": "unknown", "label": "Leverage check unavailable", "lines": [], "coins": {}}
    before = None
    try:
        lo, hi = datetime.utcnow() - timedelta(hours=30), datetime.utcnow() - timedelta(hours=22)
        doc = leverage_log_collection.find_one({"at": {"$gte": lo, "$lte": hi}}, sort=[("at", -1)])
        before = doc.get("coins") if doc else None
    except Exception as e:
        print(f"[leverage] earlier reading unavailable: {e}")
    out = assess(core, before)
    out["updatedAt"] = datetime.utcnow().isoformat() + "Z"
    _LEVERAGE_CACHE.update({"at": now, "data": out})
    try:
        leverage_log_collection.update_one({"_id": datetime.utcnow().strftime("%Y%m%d%H")}, {"$setOnInsert": {
            "at": datetime.utcnow(), "coins": core, "signal": out["signal"], "fundingAprPct": out.get("fundingAprPct"), "oiChangePct": out.get("oiChangePct")}}, upsert=True)
    except Exception as e:
        print(f"[leverage] could not log: {e}")
    return out


def get_market_mood(force: bool = False) -> Dict:
    """The traffic light for 'is it a good time to add USDC?'. Cached 10 minutes; one reading per hour is kept as a forward record."""
    from market_mood import classify, count_waiting
    now = time.time()
    if not force and _MOOD_CACHE["data"] and now - _MOOD_CACHE["at"] < 600:
        return _MOOD_CACHE["data"]
    series = _lab_series()
    btc = series.get("BTC") or []
    state = get_trader_state()
    active = state.get("autoActive") if isinstance(state.get("autoActive"), dict) else {}
    assignments = state.get("autoTierAssignments") or {}
    prices = get_prices_for_coins(sorted(assignments)) if assignments else {}
    now_ms = int(now * 1000)
    skip = set(retired_coin_codes())
    skip |= {c for c, u in (state.get("autoPausedAssets") or {}).items() if isinstance(u, (int, float)) and u > now_ms}
    waiting = count_waiting(assignments, active.get("tierActive") or {}, active.get("targets") or {}, state.get("autoCooldowns") or {}, prices, skip, now_ms)

    before = None
    try:
        since_hi, since_lo = datetime.utcnow() - timedelta(hours=22), datetime.utcnow() - timedelta(hours=30)
        doc = market_mood_log_collection.find_one({"at": {"$lte": since_hi, "$gte": since_lo}}, sort=[("at", -1)])
        before = doc.get("waiting") if doc else None
    except Exception as e:
        print(f"[mood] earlier reading unavailable: {e}")

    out = classify(btc, series, _fear_greed_value(), waiting, before)
    out["updatedAt"] = datetime.utcnow().isoformat() + "Z"
    try:
        out["leverage"] = get_leverage_check()          # extra information only; never changes the state above
    except Exception as e:
        print(f"[mood] leverage check skipped: {e}")
    _MOOD_CACHE.update({"at": now, "data": out})
    try:
        hour = datetime.utcnow().strftime("%Y%m%d%H")
        market_mood_log_collection.update_one({"_id": hour}, {"$setOnInsert": {
            "at": datetime.utcnow(), "state": out["state"], "waiting": out["waiting"], "activeSignals": out["activeSignals"], "inputs": out["inputs"],
            "leverage": (out.get("leverage") or {}).get("signal")}}, upsert=True)
    except Exception as e:
        print(f"[mood] could not log: {e}")
    return out


def get_accum_lab(params: Dict, coin: str = "ALL") -> Dict:
    """Accumulation Lab: YOUR setup (all coins averaged, or one coin with its trades) plus the preset ideas as a comparison. Read-only."""
    from accum_lab import run_custom, run_lab, clamp
    series = _lab_series()
    out = run_custom(series, params, coin)
    if not out.get("error"):
        weekly, fee, start = clamp(params.get("weekly"), 0, 1000, 25), clamp(params.get("fee"), 0, 3, 0.5) / 100, clamp(params.get("start"), 0, 1_000_000, 1000)
        presets = run_lab(series, weekly, fee, 200, start)
        out["presets"] = [{"key": k, "label": v["label"], "group": v["group"], "coinsVsDca": v["coinsVsDca"], "h1": v["h1"], "h2": v["h2"]} for k, v in presets["scenarios"].items()]
        out["verdict"] = presets["verdict"]["text"]
    return out


def get_lab_search(weekly: float = 25.0, fee_pct: float = 0.5, start: float = 1000.0) -> Dict:
    """Try a grid of setups on every coin and rank them. Read-only."""
    from accum_lab import search_best, clamp
    return search_best(_lab_series(), clamp(weekly, 0, 1000, 25), clamp(fee_pct, 0, 3, 0.5) / 100, clamp(start, 0, 1_000_000, 1000))


lab_trial_collection = db["lab_trial"]


def _sydney_today() -> datetime:
    """Today's date in Sydney (the admin's day), as a naive midnight datetime — so 'day N' rolls over at local midnight."""
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("Australia/Sydney"))
    except Exception:
        now = datetime.utcnow() + timedelta(hours=11)
    return datetime(now.year, now.month, now.day)


def get_lab_trial(start: bool = False, start_cash: float = 10000.0, topup: float = 1000.0) -> Dict:
    """Forward paper trial of the whole account (shared cash pool). Replays from the saved start date on the stored daily closes. Nothing live changes."""
    from accum_lab import run_trial, clamp, TRIAL_DAYS
    state = lab_trial_collection.find_one({"_id": "state"})
    today = _sydney_today()
    if start:
        state = {"_id": "state", "startedAt": today.strftime("%Y-%m-%d"),
                 "startCash": clamp(start_cash, 100, 1_000_000, 10000.0), "topup": clamp(topup, 0, 100_000, 1000.0)}
        lab_trial_collection.replace_one({"_id": "state"}, state, upsert=True)
    if not state:
        return {"started": False, "defaults": {"startCash": 10000, "topup": 1000}}
    days = (today - datetime.strptime(state["startedAt"], "%Y-%m-%d")).days
    out = {"started": True, "startedAt": state["startedAt"], "days": days, "trialDays": TRIAL_DAYS, "startCash": state["startCash"], "topup": state["topup"]}
    if days < 1:
        out["result"] = None
        return out
    out["result"] = run_trial(_lab_series(), days, state["startCash"], state["topup"])
    return out


# ==========================================
# Four-week paper test of dynamic coin management (changes nothing live)
# ==========================================
paper_snapshots_collection = db["paper_test_snapshots"]
paper_state_collection = db["paper_test_state"]


def take_paper_snapshot(force: bool = False) -> Dict:
    """Once a day: store every coin's numbers; weekly: decide which coins the rules WOULD switch off/on."""
    from paper_test import CORE_COINS, TEST_WEEKS, coin_status, paper_call, what_if_off, weekly_review
    from dip_report import coin_report
    today = datetime.utcnow().strftime("%Y-%m-%d")
    state = paper_state_collection.find_one({"_id": "state"}) or {"_id": "state"}
    if not force and state.get("lastSnapDate") == today:
        return {"skipped": True}

    rep = get_dip_report()
    series = _fresh_series(_REPORT_MAX_AGE_HOURS)
    card = get_scorecard("all")
    score = {c["coin"]: c for c in card["coins"]}
    ledger = _ledger_rows("all")
    buys_by_coin: Dict[str, List[Dict]] = {}
    for r in ledger:
        if r.get("side") == "buy" and r.get("coin") and r.get("ts"):
            buys_by_coin.setdefault(r["coin"], []).append({"qty": r["qty"], "price": r["price"], "ts": r["ts"].isoformat() if hasattr(r["ts"], "isoformat") else str(r["ts"])})
    assign = (get_trader_state().get("autoTierAssignments") or {})
    in_tiers = [c for c, t in assign.items() if t]

    metrics: Dict[str, Dict] = {}
    for c in rep.get("coins", []):
        coin = c["coin"]
        closes = series.get(coin) or []
        r90 = coin_report(closes[-90:]) if len(closes) >= 90 else None
        per90 = r90["perBuy"] if r90 else None
        tiers = {}
        for k in ("t1", "t2", "t3"):
            t = c["tiers"][k]
            tiers[k] = round(t["netPct"] / t["buys"], 1) if t["buys"] else None
        metrics[coin] = {"yearPerBuy": c["perBuy"], "per90": per90, "dips": c["buys"], "tiers": tiers, "price": (closes[-1] if closes else 0.0)}
    statuses = {coin: coin_status(m["yearPerBuy"], m["per90"], m["dips"], coin in CORE_COINS) for coin, m in metrics.items()}

    if not state.get("startedAt"):
        state["startedAt"] = today
        state["endsAt"] = (datetime.utcnow() + timedelta(weeks=TEST_WEEKS)).strftime("%Y-%m-%d")
    last_review = state.get("lastReviewAt")
    due = (not last_review) or (datetime.utcnow() - datetime.strptime(last_review, "%Y-%m-%d")).days >= 7
    if due:
        upd = weekly_review(statuses, in_tiers, state, today)
        state.update(upd)
        state["lastReviewAt"] = today
    state["lastSnapDate"] = today

    docs = []
    for coin, m in metrics.items():
        sc = score.get(coin) or {}
        call = paper_call(coin, statuses[coin], state)
        wi = None
        if call == "off":
            wi = what_if_off(buys_by_coin.get(coin, []), (state.get("off") or {}).get(coin, {}).get("since", today), m["price"])
        docs.append({"_id": f"{today}|{coin}", "date": today, "coin": coin, "price": m["price"], "yearPerBuy": m["yearPerBuy"], "per90": m["per90"],
                     "dips": m["dips"], "tiers": m["tiers"], "status": statuses[coin], "call": call,
                     "botPnl": sc.get("botPnl"), "keepPnl": sc.get("keepPnl"), "spent": sc.get("spent"), "heldValue": sc.get("heldValue"),
                     "whatIfOff": wi, "inTiers": coin in in_tiers})
    for d in docs:
        paper_snapshots_collection.replace_one({"_id": d["_id"]}, d, upsert=True)
    paper_state_collection.replace_one({"_id": "state"}, state, upsert=True)
    return {"ok": True, "coins": len(docs), "reviewed": due}


def get_paper_test() -> Dict:
    state = paper_state_collection.find_one({"_id": "state"}) or {}
    snaps = list(paper_snapshots_collection.find({}).sort("date", 1))
    by_coin: Dict[str, List[Dict]] = {}
    for d in snaps:
        by_coin.setdefault(d["coin"], []).append(d)
    series = _fresh_series(_REPORT_MAX_AGE_HOURS)
    coins = {}
    for coin, lst in by_coin.items():
        last = lst[-1]
        coins[coin] = {
            "status": last.get("status"), "call": last.get("call"), "yearPerBuy": last.get("yearPerBuy"), "per90": last.get("per90"),
            "tiers": last.get("tiers"), "botPnl": last.get("botPnl"), "keepPnl": last.get("keepPnl"), "spent": last.get("spent"),
            "heldValue": last.get("heldValue"), "whatIfOff": last.get("whatIfOff"), "inTiers": last.get("inTiers"),
            "pnlSeries": [(x["date"], x.get("botPnl")) for x in lst if x.get("botPnl") is not None],
            "priceSeries": [round(v, 6) for v in (series.get(coin) or [])[-90:]],
            "weeksWeak": ((state.get("streaks") or {}).get(coin) or {}).get("weak", 0),
        }
    started = state.get("startedAt")
    week = 0
    if started:
        week = min(4, (datetime.utcnow() - datetime.strptime(started, "%Y-%m-%d")).days // 7 + 1)
    return {"started": started, "ends": state.get("endsAt"), "week": week, "weeks": 4, "complete": bool(state.get("endsAt") and datetime.utcnow().strftime("%Y-%m-%d") > state["endsAt"]),
            "lastReviewAt": state.get("lastReviewAt"), "off": list((state.get("off") or {}).keys()), "on": list((state.get("on") or {}).keys()),
            "log": state.get("log") or [], "coins": coins, "snapshots": len({d["date"] for d in snaps})}


# ==========================================
# Trailing take-profit settings + after-sale tracker (admin)
# ==========================================
def get_profit_plan() -> Dict:
    """The profit-taking numbers in force for each tier (defaults plus any saved changes)."""
    from profit_plan import plan_for, DEFAULT_PLAN, PLAN_VERSION
    overrides = get_trader_state().get("autoProfitPlan")
    overrides = overrides if isinstance(overrides, dict) else {}
    return {"version": PLAN_VERSION,
            "plan": {str(t): plan_for(t, overrides) for t in (1, 2, 3)},
            "defaults": {str(t): DEFAULT_PLAN[t] for t in (1, 2, 3)}}


def save_profit_plan(tier=None, arm=None, trail=None, slice_pct=None, reset: bool = False) -> Dict:
    """Change one tier's arm level / trailing pullback / slice size (or put everything back to the defaults)."""
    from profit_plan import plan_for, DEFAULT_PLAN
    current = get_trader_state().get("autoProfitPlan")
    overrides = {} if reset or not isinstance(current, dict) else {k: dict(v) for k, v in current.items() if isinstance(v, dict)}
    if not reset:
        if int(tier) not in (1, 2, 3):
            raise ValueError("tier must be 1, 2 or 3")
        entry = overrides.setdefault(str(int(tier)), {})
        for key, val in (("arm", arm), ("trail", trail), ("slice", slice_pct)):
            if val is not None:
                entry[key] = float(val)
    clean = {}
    for t in (1, 2, 3):
        p = plan_for(t, overrides)
        if p != {k: float(v) for k, v in DEFAULT_PLAN[t].items()}:
            clean[str(t)] = p
    save_trader_state({"autoProfitPlan": clean})
    return get_profit_plan()


def get_trailing_overview() -> Dict:
    from trailing import clean_config
    st = get_trader_state()
    armed = st.get("autoTrail") or {}
    return {"config": clean_config(st.get("autoTrailingConfig")),
            "armed": [{"signal": k, "high": v.get("high"), "since": v.get("at")} for k, v in armed.items()]}


def save_trailing_config(enabled=None, pullback=None, cap=None) -> Dict:
    from trailing import clean_config
    cur = clean_config(get_trader_state().get("autoTrailingConfig"))
    if enabled is not None:
        cur["enabled"] = bool(enabled)
    if pullback is not None:
        cur["pullbackPct"] = float(pullback)
    if cap is not None:
        cur["capPct"] = float(cap)
    cur = clean_config(cur)
    save_trader_state({"autoTrailingConfig": cur})
    return get_trailing_overview()


def get_after_sales(days: int = 60) -> Dict:
    from after_sales import after_sales
    since = datetime.utcnow() - timedelta(days=max(1, min(int(days), 365)))
    sells = []
    for d in trades_collection.find({"type": "sell", "timestamp": {"$gte": since}}, {"coin": 1, "amount": 1, "price": 1, "timestamp": 1}):
        sells.append({"coin": d.get("coin"), "qty": d.get("amount"), "price": d.get("price"), "ts": d.get("timestamp")})
    for d in user_trades_collection.find({"side": "sell", "timestamp": {"$gte": since}}, {"coin": 1, "quantity": 1, "price": 1, "timestamp": 1}):
        sells.append({"coin": d.get("coin"), "qty": d.get("quantity"), "price": d.get("price"), "ts": d.get("timestamp")})
    series = _fresh_series(_REPORT_MAX_AGE_HOURS)
    out = after_sales(sells, series, time.time())
    out["days"] = days
    return out
