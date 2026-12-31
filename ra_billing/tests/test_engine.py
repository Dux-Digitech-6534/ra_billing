"""Engine tests with invented data. No database needed."""
import json, os, unittest
from ra_billing import engine as e
HERE = os.path.dirname(os.path.abspath(__file__))
load = lambda n: json.load(open(os.path.join(HERE, "..", "data", n), encoding="utf-8"))
TEMPLATES, X = load("milestone_templates.json"), load("test_scenario.json")
TPL = {t["template_name"]: dict(rate_method=t["rate_method"], stages=[[s["stage_name"], s["percent"]] for s in t["stages"]]) for t in TEMPLATES}


class Money(unittest.TestCase):
    """Small examples that can be checked by hand"""
    def test_stage_rates(self):
        L = lambda t, rate, stage, q, **k: e.line_amount(dict(rate=rate, milestone_template=t, **k), stage, q, TPL)
        self.assertEqual(L("Pipe", 200.3, 2, 100), 3005.0)  # 15% is 30.045, rounded to 30.05
        self.assertEqual(L("Overhead Tank", 200.3, 1, 100), 3004.5)  # the same 15%, not rounded
        self.assertEqual(L("Full", 90, 0, 10, royalty_rate=15), 750.0)  # royalty comes off the rate

    def test_words(self):
        self.assertEqual(e.in_words(1234567), "Twelve Lakh Thirty Four Thousand Five Hundred Sixty Seven")

    def test_previous_and_recovery(self):
        item = dict(item_code="ZZA-002", town="ZZA", item_name="Excavation", description="", original_qty=100, rate=135, royalty_rate=0, milestone_template="Full", base_item="", rate_slab="Base")
        bill = lambda no, q: dict(town="ZZA", ra_no=no, status="Paid", items=[dict(boq_item="ZZA-002", stage_idx=0, this_qty=q, this_amount=q * 135)])
        bills = [bill(1, 60), bill(2, 30)]
        self.assertEqual(e.previous(bills, "ZZA"), {("ZZA-002", 0): (90, 12150)})
        less = [dict(vo_no=1, status="Approved", items=[dict(boq_item="ZZA-002", qty_change=-20)])]
        self.assertEqual([(x["this_qty"], x["this_amount"]) for x in e.recovery_lines([item], less, bills, "ZZA", TPL)], [(-10, -1350)])

    def test_next_bill_recovers(self):
        item = dict(item_code="ZZA-002", town="ZZA", item_name="Excavation", description="", original_qty=100, rate=135, royalty_rate=0, milestone_template="Full", base_item="", rate_slab="Base")
        paid = dict(town="ZZA", ra_no=1, status="Paid", items=[dict(boq_item="ZZA-002", stage_idx=0, this_qty=95, this_amount=12825)])
        less = [dict(vo_no=1, status="Approved", items=[dict(boq_item="ZZA-002", qty_change=-20)])]
        b = dict(town="ZZA", ra_no=2, items=[])
        b["items"] = e.build_bill(b, [item], less, [paid], [], [], TPL)["items"]
        self.assertEqual((len(b["items"]), e.money(b)["net"]), (1, -2025))


class Scenario(unittest.TestCase):
    def bill(self, no, items, vos, bills, entries, meas, man=(), prov=()):
        b = dict(town="ZZA", ra_no=no, status="Draft", include_provisional=1, recover_excess=1, items=[], manual_holds=list(man),
                 provisional=list(prov), deductions=X["deductions"])
        r = e.build_bill(b, items, vos, bills, entries, meas, TPL)
        b.update(items=r["items"], holds=r["holds"])
        u = e.untested_percent(b, items, bills)
        c = e.check_bill(b, items, vos, bills, TPL, X["provisional_sums"], r["unlinked"], u)
        out = dict(lines=b["items"], holds=[h for h in b["holds"] if h["hold_after"] or h["hold_before"]],
                   money={k: v for k, v in e.money(b).items() if k != "rows"}, untested_percent=u,
                   checks=[[x["level"], x["code"], x["boq_item"], x["stage_idx"]] for x in c])
        return b, out

    def test_two_bills(self):
        a, v = X["ra1"], X["variation_1"]
        self.assertEqual(self.bill(1, X["boq_items"], [], [], a["entries"], a["measurements"], prov=X["provisional_claim"])[1], a["at_submit"])
        rows = [dict(a["entries"][0], length=a["correction"]["new"])] + a["entries"][1:]
        b1, got = self.bill(1, X["boq_items"], [], [], rows, a["measurements"], a["manual_holds"], X["provisional_claim"])
        self.assertEqual(got, a["after_check"])
        b1["status"] = "PIU Approved"
        self.assertEqual(list(e.split_variation(X["boq_items"], [], "ZZA-005", 100)), v["split"])
        r2 = X["ra2"]
        self.assertEqual(self.bill(2, X["boq_items"] + [v["slab_item"]], [v], [b1], r2["entries"], [], r2["manual_holds"])[1], r2["expected"])

    def test_rules(self):
        def codes(line, **k):
            b = dict(town="ZZA", ra_no=1, items=[line] if line else [], provisional=[], deductions=[])
            return [(c["level"], c["code"]) for c in e.check_bill(b, X["boq_items"], [], [], TPL, [], **k)]
        L = lambda **k: dict(dict(boq_item="ZZA-002", stage_idx=0, this_qty=1200, this_amount=120000, source="Adjustment", reason="x"), **k)
        self.assertEqual(codes(None), [("error", "EMPTY")])
        self.assertEqual(codes(L()), [("error", "EXCESS")])
        self.assertEqual(codes(L(this_qty=-1)), [("error", "NEGATIVE")])
        self.assertEqual(codes(L(this_qty=5, reason="")), [("error", "REASON")])
        self.assertEqual(codes(L(boq_item="ZZA-005", stage_idx=2, this_qty=5)), [("warning", "SEQUENCE")])
        self.assertEqual(codes(L(this_qty=5), unlinked=["dlc"]), [("error", "UNLINKED")])

    def test_block_rule_and_links(self):
        b = dict(town="ZZA", ra_no=1, items=[])
        run = lambda **k: e.build_bill(b, X["boq_items"], [], [], X["ra1"]["entries"], [], TPL, **k)
        lay = lambda r: next(x["this_qty"] for x in r["items"] if (x["boq_item"], x["stage_idx"]) == ("ZZA-005", 2))
        self.assertEqual((lay(run()), lay(run(rule="Block"))), (500, 520))
        self.assertNotIn("ZZA-011", [x["boq_item"] for x in run(links={"car": "-"})["items"]])
        odd = [dict(X["ra1"]["entries"][0], dia="400")]
        self.assertEqual(e.build_bill(b, X["boq_items"], [], [], odd, [], TPL)["unlinked"], ["pipe:HDPE:400:lay"])

    def test_depth_given_as_total(self):
        r = dict(X["ra1"]["entries"][0], depth_basis="Total with CC")
        q = {x["role"]: round(x["qty"], 4) for x in e.derive(r)}
        self.assertEqual((q["cc"], q["soil"]), (1.5, 78.5))


if __name__ == "__main__":
    unittest.main()
