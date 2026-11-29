"""
Wallet app core with a referral bonus chain.

Rules
-----
* A new customer can sign up with a referral code of an existing customer.
* Whenever a customer makes a transfer, a fee is charged. A share of that fee
  is paid as bonus UP the chain of inviters:
      level 1 = who invited the sender
      level 2 = who invited that person, ... and so on upward.
  (Equivalently: every inviter earns whenever anyone below them transacts.)
* Bonuses are paid from the platform's fee, never from other customers'
  money and never for just signing someone up.
* All money is stored as integer minor units (e.g. cents / santim).
"""
import secrets
import sqlite3
import time

PLATFORM_ID = 1  # system account that collects fees

# --- Configuration ---------------------------------------------------------
FEE_RATE_BPS = 100            # 1.00% transfer fee (basis points)
LEVEL_RATES_BPS = [2000, 1000, 500, 250, 125]
# Each level gets this many basis points OF THE FEE:
# L1 20%, L2 10%, L3 5%, L4 2.5%, L5 1.25%  -> max 38.75% of the fee.
# Lengthen the list for deeper chains; keep the total well below 100%.

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  phone TEXT UNIQUE NOT NULL,
  referral_code TEXT UNIQUE NOT NULL,
  referred_by INTEGER REFERENCES users(id),
  balance INTEGER NOT NULL DEFAULT 0 CHECK(balance >= 0),
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS transactions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sender_id INTEGER NOT NULL,
  receiver_id INTEGER NOT NULL,
  amount INTEGER NOT NULL,
  fee INTEGER NOT NULL,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  kind TEXT NOT NULL,          -- deposit | transfer_out | transfer_in | fee | referral_bonus
  amount INTEGER NOT NULL,     -- signed: + credit, - debit
  tx_id INTEGER,
  source_user_id INTEGER,      -- for bonuses: whose transaction triggered it
  level INTEGER,               -- for bonuses: depth in the chain
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_user ON ledger(user_id);
"""


class WalletError(Exception):
    pass


class Wallet:
    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        if not self.db.execute("SELECT 1 FROM users WHERE id=?", (PLATFORM_ID,)).fetchone():
            self.db.execute(
                "INSERT INTO users(id,name,phone,referral_code,created_at) VALUES(?,?,?,?,?)",
                (PLATFORM_ID, "PLATFORM", "platform", "PLATFORM", time.time()),
            )
            self.db.commit()

    # --- users -------------------------------------------------------------
    def register(self, name, phone, referral_code=None):
        referrer = None
        if referral_code:
            row = self.db.execute(
                "SELECT id FROM users WHERE referral_code=? AND id<>?",
                (referral_code, PLATFORM_ID),
            ).fetchone()
            if not row:
                raise WalletError("invalid referral code")
            referrer = row["id"]
        code = secrets.token_hex(4).upper()
        try:
            cur = self.db.execute(
                "INSERT INTO users(name,phone,referral_code,referred_by,created_at) VALUES(?,?,?,?,?)",
                (name, phone, code, referrer, time.time()),
            )
            self.db.commit()
        except sqlite3.IntegrityError:
            raise WalletError("phone already registered")
        return cur.lastrowid, code

    def balance(self, user_id):
        return self.db.execute("SELECT balance FROM users WHERE id=?", (user_id,)).fetchone()["balance"]

    def upline(self, user_id, max_levels=None):
        """Yield (level, inviter_id) walking up the invitation chain."""
        max_levels = max_levels or len(LEVEL_RATES_BPS)
        level, seen = 0, {user_id}
        current = user_id
        while level < max_levels:
            row = self.db.execute("SELECT referred_by FROM users WHERE id=?", (current,)).fetchone()
            if not row or row["referred_by"] is None or row["referred_by"] in seen:
                return
            current = row["referred_by"]
            seen.add(current)
            level += 1
            yield level, current

    def downline_count(self, user_id):
        """Total people below this user (whole tree)."""
        row = self.db.execute(
            """WITH RECURSIVE t(id) AS (
                 SELECT id FROM users WHERE referred_by=?
                 UNION ALL SELECT u.id FROM users u JOIN t ON u.referred_by=t.id)
               SELECT COUNT(*) c FROM t""",
            (user_id,),
        ).fetchone()
        return row["c"]

    # --- money -------------------------------------------------------------
    def _entry(self, user_id, kind, amount, tx_id=None, source=None, level=None):
        self.db.execute(
            "UPDATE users SET balance = balance + ? WHERE id=?", (amount, user_id)
        )
        self.db.execute(
            "INSERT INTO ledger(user_id,kind,amount,tx_id,source_user_id,level,created_at) VALUES(?,?,?,?,?,?,?)",
            (user_id, kind, amount, tx_id, source, level, time.time()),
        )

    def deposit(self, user_id, amount):
        """Cash-in (in production: confirmed by a payment provider)."""
        if amount <= 0:
            raise WalletError("amount must be positive")
        with self.db:
            self._entry(user_id, "deposit", amount)

    def transfer(self, sender_id, receiver_id, amount):
        if amount <= 0:
            raise WalletError("amount must be positive")
        if sender_id == receiver_id:
            raise WalletError("cannot send to yourself")
        fee = amount * FEE_RATE_BPS // 10_000
        if self.balance(sender_id) < amount + fee:
            raise WalletError("insufficient funds")
        try:
            with self.db:  # atomic: everything or nothing
                tx_id = self.db.execute(
                    "INSERT INTO transactions(sender_id,receiver_id,amount,fee,created_at) VALUES(?,?,?,?,?)",
                    (sender_id, receiver_id, amount, fee, time.time()),
                ).lastrowid
                self._entry(sender_id, "transfer_out", -amount, tx_id)
                self._entry(sender_id, "fee", -fee, tx_id)
                self._entry(receiver_id, "transfer_in", amount, tx_id)
                paid = self._pay_bonuses(sender_id, fee, tx_id)
                self._entry(PLATFORM_ID, "fee", fee - paid, tx_id)  # platform keeps the rest
        except sqlite3.IntegrityError:
            raise WalletError("insufficient funds")
        return tx_id

    def _pay_bonuses(self, sender_id, fee, tx_id):
        total = 0
        for level, inviter in self.upline(sender_id):
            bonus = fee * LEVEL_RATES_BPS[level - 1] // 10_000
            if bonus > 0:
                self._entry(inviter, "referral_bonus", bonus, tx_id, sender_id, level)
                total += bonus
        return total

    def statement(self, user_id):
        return [dict(r) for r in self.db.execute(
            "SELECT kind,amount,level,source_user_id,tx_id FROM ledger WHERE user_id=? ORDER BY id", (user_id,))]

    def audit(self):
        """Money in the system must equal deposits. Returns (total_balances, total_deposits)."""
        bal = self.db.execute("SELECT SUM(balance) s FROM users").fetchone()["s"] or 0
        dep = self.db.execute("SELECT SUM(amount) s FROM ledger WHERE kind='deposit'").fetchone()["s"] or 0
        return bal, dep
