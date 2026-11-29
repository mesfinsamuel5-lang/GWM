import unittest
from wallet import Wallet, WalletError, PLATFORM_ID


class T(unittest.TestCase):
    def setUp(self):
        self.w = Wallet()
        # chain: A invited B, B invited C, C invited D
        self.a, ca = self.w.register("A", "1")
        self.b, cb = self.w.register("B", "2", ca)
        self.c, cc = self.w.register("C", "3", cb)
        self.d, cd = self.w.register("D", "4", cc)
        self.e, _ = self.w.register("E", "5")  # outsider
        self.w.deposit(self.d, 1_000_000)

    def test_bonus_flows_up_the_whole_chain(self):
        self.w.transfer(self.d, self.e, 100_000)  # fee = 1000
        self.assertEqual(self.w.balance(self.c), 200)  # L1 20%
        self.assertEqual(self.w.balance(self.b), 100)  # L2 10%
        self.assertEqual(self.w.balance(self.a), 50)   # L3 5%
        self.assertEqual(self.w.balance(PLATFORM_ID), 650)

    def test_no_bonus_for_signup_only(self):
        self.assertEqual(self.w.balance(self.a), 0)

    def test_money_conserved(self):
        self.w.transfer(self.d, self.e, 123_457)
        bal, dep = self.w.audit()
        self.assertEqual(bal, dep)

    def test_insufficient_funds_rolls_back(self):
        with self.assertRaises(WalletError):
            self.w.transfer(self.e, self.d, 10)
        self.assertEqual(self.w.balance(self.c), 0)

    def test_bad_referral_code(self):
        with self.assertRaises(WalletError):
            self.w.register("X", "9", "NOPE")

    def test_downline_count(self):
        self.assertEqual(self.w.downline_count(self.a), 3)


if __name__ == "__main__":
    unittest.main()
