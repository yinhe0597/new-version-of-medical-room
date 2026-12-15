import unittest
from dataclasses import replace
from datetime import date, timedelta

from backend.app.services.stock_plan import BatchStock, BatchUnavailable, plan_issue, suggest_batches


TODAY = date(2026, 12, 16)
STOCK = BatchStock("sku-A", "lot-1", 10, 1, 20, 2, TODAY + timedelta(days=30))


def issue(stock, packs=0, portions=0):
    return plan_issue(stock, whole_packs=packs, portions=portions, today=TODAY)


class StockPlanTests(unittest.TestCase):
    def test_repeated_single_units_open_only_two_boxes(self):
        stock = STOCK
        for step in range(1, 21):
            plan = issue(stock, portions=1)
            self.assertEqual(plan.opened_packs, int(step in (1, 11)))
            stock = plan.after
            self.assertEqual(stock.total_units, 20 - step)
            if step == 2:
                self.assertEqual((stock.sealed_packs, stock.loose_units), (1, 8))
        with self.assertRaises(BatchUnavailable):
            issue(stock, portions=1)

    def test_sealed_packs_reserved_before_opening(self):
        stock = replace(STOCK, total_units=17, sealed_packs=1)
        self.assertEqual(issue(stock, 1, 7).after.total_units, 0)
        with self.assertRaises(BatchUnavailable):
            issue(stock, 1, 8)
        self.assertEqual(issue(stock, portions=8).after.loose_units, 9)

    def test_loose_units_are_not_sealed(self):
        stock = replace(STOCK, sealed_packs=0)
        with self.assertRaises(BatchUnavailable):
            issue(stock, 1)
        self.assertEqual(issue(stock, portions=15).after.loose_units, 5)

    def test_multi_unit_portions_and_no_split(self):
        plan = issue(replace(STOCK, retail_amount=2), portions=3)
        self.assertEqual((plan.issued_units, plan.after.loose_units), (6, 4))
        sealed_only = replace(STOCK, retail_amount=None)
        with self.assertRaises(BatchUnavailable):
            issue(sealed_only, portions=1)
        self.assertEqual(issue(sealed_only, 1).after.sealed_packs, 1)

    def test_top_up_preserves_open_remainder(self):
        after = issue(STOCK, portions=3).after.receive(4)
        self.assertEqual((after.total_units, after.sealed_packs, after.loose_units), (57, 5, 7))
        for invalid in (True, 0, -1, 1.5, 214748365):
            with self.assertRaises(ValueError):
                STOCK.receive(invalid)

    def test_reversal_does_not_reseal_opened_box(self):
        plan = issue(STOCK, portions=3)
        self.assertEqual(plan.reverse(plan.after, confirmed_sealed_packs=1), STOCK)
        self.assertEqual(plan.reverse(plan.after, confirmed_sealed_packs=0), replace(STOCK, sealed_packs=1))
        current = issue(plan.after, portions=1).after.receive(1)
        restored = plan.reverse(current, confirmed_sealed_packs=0)
        self.assertEqual((restored.total_units, restored.sealed_packs, restored.loose_units), (29, 2, 9))
        with self.assertRaises(ValueError):
            plan.reverse(current, confirmed_sealed_packs=2)
        with self.assertRaises(ValueError):
            plan.reverse(replace(current, group_code="lot-2"), confirmed_sealed_packs=0)

    def test_invalid_stock_and_quantities_are_rejected(self):
        for changes in (dict(total_units=-1), dict(sealed_packs=3), dict(pack_amount=0),
                        dict(retail_amount=3), dict(retail_amount=0), dict(total_units=2**31)):
            with self.assertRaises(ValueError):
                replace(STOCK, **changes)
        for invalid in (0, False, True, -1, 1.1, "1", 2**31):
            with self.assertRaises(ValueError):
                issue(STOCK, portions=invalid)

    def test_only_confirmed_matching_batches_in_expiry_order(self):
        candidates = [STOCK, replace(STOCK, group_code="old", expiry_date=TODAY - timedelta(days=1)),
                      replace(STOCK, group_code="unknown", expiry_date=None),
                      replace(STOCK, group_code="different", product_id="sku-B"),
                      replace(STOCK, group_code="portion", retail_amount=2),
                      replace(STOCK, group_code="small", sealed_packs=0, total_units=1),
                      replace(STOCK, group_code="today", expiry_date=TODAY),
                      replace(STOCK, group_code="open", sealed_packs=1)]
        results = suggest_batches(candidates, product_id="sku-A", pack_amount=10, retail_amount=1,
                                  whole_packs=0, portions=3, today=TODAY)
        self.assertEqual([p.before.group_code for p in results], ["today", "open", "lot-1"])

    def test_exhaustive_small_balances(self):
        for size in range(1, 9):
            for sealed in range(4):
                for loose in range(2 * size + 1):
                    total = sealed * size + loose
                    stock = replace(STOCK, pack_amount=size, total_units=total, sealed_packs=sealed)
                    for packs in range(sealed + 2):
                        for qty in range(total + 2):
                            if not (packs or qty):
                                continue
                            if packs > sealed or packs * size + qty > total:
                                with self.assertRaises(BatchUnavailable):
                                    issue(stock, packs, qty)
                                continue
                            plan = issue(stock, packs, qty)
                            self.assertEqual(plan.after.total_units, total - packs * size - qty)
                            self.assertGreaterEqual(plan.after.loose_units, 0)
                            self.assertEqual(plan.after.sealed_packs, min(sealed - packs, plan.after.total_units // size))
                            self.assertEqual(plan.reverse(plan.after, confirmed_sealed_packs=packs + plan.opened_packs), stock)
