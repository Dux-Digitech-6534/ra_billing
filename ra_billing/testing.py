# Copyright (c) 2026, DUX Digitech. All rights reserved.
"""Test plan, parts A to E, on the project ZZ - TEST.

    bench --site <site> execute ra_billing.testing.run --kwargs '{"lists": 1}'
    bench --site <site> execute ra_billing.testing.cleanup

The test needs its own project and towns in Site Project and Town At Project. HSC and the other apps show these too, so
they are made only with lists=1, and cleanup() takes them away.

run() works through api.py as the correct user, prints one line per check, and leaves ZZ-TEST on the site.
cleanup() removes only ZZ-TEST and the five test users."""
import csv
import json
import threading
import unittest

import frappe
from frappe.utils import add_days, flt, today

from ra_billing import api, boq, engine, guard, masters
from ra_billing.permissions import ROLES

PROJECT = "ZZ - TEST"  # in Site Project
PACK = "ZZ-TEST"
USERS = {k: f"ra.{n}@example.com" for k, n in (("site", "site"), ("bill", "bill"), ("pmc", "pmc"), ("piu", "piu"), ("acc", "accounts"))}
RESULT = []


class as_user:
	def __init__(self, key):
		self.user = USERS.get(key, key)

	def __enter__(self):
		self.before = frappe.session.user
		frappe.set_user(self.user)

	def __exit__(self, *a):
		frappe.set_user(self.before)


def line(no, what, expected, actual, ok):
	RESULT.append(dict(no=no, what=what, expected=str(expected), actual=str(actual), ok=bool(ok)))
	print(f"{'PASS' if ok else 'FAIL'}  {no:<5} {what} | expected: {expected} | actual: {actual}")


def same(no, what, expected, actual, tolerance=0.005):
	num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
	line(no, what, expected, actual, abs(expected - actual) <= tolerance if num(expected) and num(actual) else expected == actual)


def refused(no, what, user, fn, contains=""):
	"""The call must raise. Whatever it did is undone."""
	frappe.db.savepoint("ra_refused")
	frappe.clear_messages()
	try:
		with as_user(user):
			fn()
		said, ok = "NOT refused", False
	except Exception as e:
		log = " ".join(str(m.get("message") if isinstance(m, dict) else m) for m in frappe.get_message_log())
		said = frappe.utils.strip_html(f"{e} {log}").strip()
		said = f"{type(e).__name__}: {said}"
		ok = contains.lower() in said.lower() and not isinstance(e, (TypeError, AttributeError, KeyError, NameError))
	frappe.db.rollback(save_point="ra_refused")
	frappe.clear_messages()
	line(no, what, f"Refused{': ' + contains if contains else ''}", said[:170], ok)


def scenario():
	with open(frappe.get_app_path("ra_billing", "data", "test_scenario.json"), encoding="utf-8") as f:
		return json.load(f)


def boq_sections():
	"""The test CSV, in the shape the page sends"""
	out = []
	with open(frappe.get_app_path("ra_billing", "data", "test_boq_zza.csv"), encoding="utf-8-sig", newline="") as f:
		for r in list(csv.reader(f))[1:]:
			if r[0].isalpha():
				out.append({"name": r[1], "kind": "prov" if "provisional" in r[1].lower() else "work", "items": []})
			else:
				out[-1]["items"].append({"no": r[0], "name": r[1], "description": "", "uom": r[2], "qty": r[3] or 1, "rate": r[4]})
	return out


def other(m):
	return dict(m, entry_type="Other item")


def bill_lines(name):
	doc = frappe.get_doc("RA Bill", name)
	return sorted((x.boq_item, x.stage_idx, engine.r4(x.this_qty), engine.r2(x.this_amount), x.source) for x in doc.items)


def want_lines(exp):
	return sorted((x["boq_item"], x["stage_idx"], engine.r4(x["this_qty"]), engine.r2(x["this_amount"]), x["source"]) for x in exp["lines"])


def check_bill(no, name, exp):
	doc = frappe.get_doc("RA Bill", name)
	got, want = bill_lines(name), want_lines(exp)
	same(no, f"{name} lines, quantity, amount, source", f"{len(want)} lines", f"{len(got)} lines" if got == want else f"different: {sorted(set(got) ^ set(want))}")
	m = exp["money"]
	for f, k in (("works_amount", "works"), ("gross_amount", "gross"), ("total_deductions", "deductions"), ("net_payable", "net")):
		same(no, f"{name} {k}", m[k], flt(doc.get(f)))
	hold = lambda rows: sorted((h["boq_item"], h["stage_idx"], flt(h["hold_before"]), flt(h["measured_qty"]), flt(h["billed_qty"]), flt(h["hold_after"]), flt(h["manual_qty"])) for h in rows if h["hold_after"] or h["hold_before"])
	same(no, f"{name} hold statement", hold(exp["holds"]), hold([h.as_dict() for h in doc.holds]))
	return doc


# ---------------------------------------------------------------- set up and clean up
def make_users():
	for key, email in USERS.items():
		if frappe.db.exists("User", email):
			u = frappe.get_doc("User", email)
			u.enabled = 1
		else:
			u = frappe.get_doc({"doctype": "User", "email": email, "first_name": "RA Test", "last_name": key.upper(), "send_welcome_email": 0, "user_type": "System User"})
			u.flags.no_welcome_mail = True
		u.set("roles", [{"role": ROLES[key]}])
		u.flags.ignore_permissions = True
		u.save()


def in_lists(project, *towns):
	"""{town name: record} of the shared lists, made when it is missing. Only for tests"""
	if not frappe.flags.ra_test_lists:
		frappe.throw("This test adds a project and towns to Site Project and Town At Project, which other apps show too. Run it with lists=1")
	if not frappe.db.exists(masters.PROJECT, project):
		frappe.get_doc({"doctype": masters.PROJECT, "project_name": project}).insert(ignore_permissions=True)
	out = {}
	for t in towns:
		name = frappe.db.get_value(masters.TOWN, {"project_name": project, "town_name": t}, "name")
		out[t] = name or frappe.get_doc({"doctype": masters.TOWN, "project_name": project, "town_name": t, "display_name": f"{t} - {project}"}).insert(ignore_permissions=True).name
	return out


def Z(code):
	"""The town with this short code: its record in Town At Project"""
	return frappe.db.get_value("RA Contract Town", {"short_code": code}, "town")


def with_records(X):
	"""Short codes of towns in the scenario become records"""
	for v in X.values() if isinstance(X, dict) else X:
		if isinstance(v, (dict, list)):
			with_records(v)
	if isinstance(X, dict) and str(X.get("town") or "").startswith("ZZ"):
		X["town"] = Z(X["town"])


def limit(user, *towns):
	"""User Permissions on towns, as HSC uses them"""
	for n in frappe.get_all("User Permission", filters={"user": user}, pluck="name", limit_page_length=0):
		frappe.delete_doc("User Permission", n, ignore_permissions=True, force=True)
	for t in towns:
		frappe.get_doc({"doctype": "User Permission", "user": user, "allow": masters.TOWN, "for_value": t, "apply_to_all_doctypes": 1}).insert(ignore_permissions=True)
	frappe.clear_cache(user=user)


def run(lists=0):
	if frappe.session.user != "Administrator":
		frappe.throw("Run this from the command line")
	frappe.flags.ra_test_lists = lists
	if frappe.db.exists(masters.CONTRACT, PROJECT):
		frappe.throw("ZZ-TEST is already there. Run ra_billing.testing.cleanup first")
	RESULT.clear()
	X = scenario()
	part_a()
	make_users()
	frappe.db.commit()
	# each part is saved when it ends, so that a failure leaves its records to look at
	for part in (part_c, part_d, part_e):
		try:
			part(X)
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			line(part.__name__[-1].upper(), "This part stopped", "no error", frappe.get_traceback()[-900:], False)
	bad = [r for r in RESULT if not r["ok"]]
	print(f"\n{len(RESULT) - len(bad)} passed, {len(bad)} failed")
	return {"passed": len(RESULT) - len(bad), "failed": [r["no"] + " " + r["what"] for r in bad]}


def cleanup(project=PROJECT):
	if project != PROJECT:
		frappe.throw("This command removes only ZZ - TEST")
	if frappe.session.user != "Administrator":
		frappe.throw("Run this from the command line")
	towns = frappe.get_all(masters.TOWN, filters={"project_name": PROJECT}, pluck="name") or [""]
	n = 0
	frappe.flags.ra_cleanup = True
	try:
		with guard.internal():
			jobs = [(d, {"town": ["in", towns]}) for d in ("RA Site Entry", "RA Measurement", "RA Bill", "RA Site Upload")]
			jobs += [("RA Variation Order", {"ra_project": PROJECT})]
			# slabs before their base items
			jobs += [("RA BOQ Item", {"town": ["in", towns], "base_item": ["is", "set"]}), ("RA BOQ Item", {"town": ["in", towns]}), ("RA Provisional Sum", {"town": ["in", towns]})]
			jobs += [("RA Open Point", {"ra_project": PROJECT}), (masters.CONTRACT, {"name": PROJECT}), ("User Permission", {"user": ["in", list(USERS.values())]}), ("User", {"name": ["in", list(USERS.values())]})]
			jobs += [(masters.TOWN, {"project_name": PROJECT}), (masters.PROJECT, {"name": PROJECT})]
			for doctype, filters in jobs:
				for name in frappe.get_all(doctype, filters=filters, pluck="name", limit_page_length=0):
					frappe.delete_doc(doctype, name, force=True, ignore_permissions=True, delete_permanently=True)
					n += 1
	finally:
		frappe.flags.ra_cleanup = False
	frappe.db.commit()
	print(f"Removed {n} records of ZZ-TEST and its test users")


# ---------------------------------------------------------------- A
def part_a():
	from ra_billing.tests import test_engine

	result = unittest.TestResult()
	unittest.defaultTestLoader.loadTestsFromModule(test_engine).run(result)
	same("A2", "Engine tests in the app", "8 tests, 0 failed", f"{result.testsRun} tests, {len(result.failures) + len(result.errors)} failed")


# ---------------------------------------------------------------- C
def part_c(X):
	towns = in_lists(PROJECT, *(t["town_name"] for t in X["project"]["towns"]))
	with as_user("Administrator"):
		api.save_project({"name": PROJECT, "work_name": "Test entries", "client": "Test client", "contractor": "Test contractor"})
		for t in X["project"]["towns"]:
			api.save_town({"name": towns[t["town_name"]], "town_code": t["town_code"]})
	with_records(X)
	with as_user("bill"):
		r = api.import_boq(Z("ZZA"), "test_boq_zza.csv", boq_sections())
	items = frappe.get_all("RA BOQ Item", filters={"town": Z("ZZA")}, fields=["name", "original_qty", "rate", "milestone_template"], order_by="name")
	with as_user("bill"):
		town = next(t for t in api.save_town({"name": Z("ZZA"), "town_code": "ZZA", "om_value": 250000, "asset_value": 50000})["state"]["towns"] if t["id"] == Z("ZZA"))
		value = next(p["value"] for p in api.get_projects() if p["id"] == PROJECT)
	same("C1", "O&M and asset fund saved, and in the project value", [250000.0, 50000.0, 3339080.0], [town["om"], town["ast"], value])
	refused("C1", "O&M below zero", "bill", lambda: api.save_town({"name": Z("ZZA"), "town_code": "ZZA", "om_value": -1}), "below zero")
	same("C1", "BOQ import, work items and provisional sums", [11, 1], [r["items"], r["provisional"]])
	same("C1", "Value of the work items", 2939080.0, engine.r2(sum(flt(i.original_qty) * flt(i.rate) for i in items)))
	same("C1", "Provisional sum", 100000.0, flt(frappe.db.get_value("RA Provisional Sum", "ZZA-PS-12", "provision")))
	same("C1", "Payment stages", {"ZZA-005": "Pipe", "ZZA-006": "Equipment", "ZZA-007": "Overhead Tank"}, {i.name: i.milestone_template for i in items if i.milestone_template != "Full"})
	with as_user("bill"):
		api.set_item_royalty("ZZA-003", 45)
	mixed = [dict(item_code=c, item_name=n, description=d, milestone_template="Pipe", original_qty=1) for c, n, d in (
		("a", "110 mm dia GI pipe", ""), ("b", "110 mm dia", "Laying and jointing of uPVC pipes with CI fittings"), ("c", "110 mm dia HDPE pipe", "with MS flanges"), ("d", "DI K-9 pipe, 110 mm dia", "ductile cast iron"))]
	same("C8", "Each type of pipe goes to its own BOQ item", {"GI": "a", "PVC": "b", "HDPE": "c", "DI": "d", "MS": ""}, {k: engine.auto_link(mixed, {i["item_code"]: 1 for i in mixed}, k + "110") for k in ("GI", "PVC", "HDPE", "DI", "MS")})
	same("C8", "Payment stages of other pipes", ["Pipe", "Pipe", "Full"], [boq.guess_template(*x) for x in (("80 mm dia GI pipe", "Providing, laying and jointing"), ("160 mm uPVC pipe, laying", ""), ("MS black pipe 32 mm dia for encasing", "Supply, laying"))])
	same("C8", "Payment stages of lines that name only a size", ["Equipment", "Equipment", "Equipment", "Full", "Full"], [boq.guess_template(*x) for x in (
		("100 mm dia", "PN 1.6 – Supply of D/F sluice valves"), ("50 mm dia", "Air Valve Supply of Single/Double chamber DI air valve"), ("17 LPS discharge and 40 M head", "Clear Water Pump Sets – 17 LPS"),
		("Prime coat", "bitumen emulsion, 0.6 kg/sqm"), ("HDPE Pipe welding sets", "Equipment"))])
	same("C1", "Royalty of ZZA-003", 45.0, flt(frappe.db.get_value("RA BOQ Item", "ZZA-003", "royalty_rate")))

	A = X["ra1"]
	sheet = A["entries"] + [other(m) for m in A["measurements"]]
	info = {"file_name": "Site-data-RA-1.xlsx", "upload_type": "Excel or CSV"}
	with as_user("site"):
		r = api.save_site_rows(Z("ZZA"), sheet, 0, info)
		again = api.save_site_rows(Z("ZZA"), sheet, 0, info)
	same("C2", "Upload: saved, already there", [7, 0], [r["saved"], r["skipped"]])
	same("C2", "Same file again: saved, already there", [0, 7], [again["saved"], again["skipped"]])
	names = _town_rows(Z("ZZA"))
	with as_user("bill"):
		same("C2", "Marked as checked", 7, api.set_site_rows(names, "check")["count"])
		r = api.create_bill(Z("ZZA"), "2026-12-01", "2026-12-15")
		same("C3", "Draft with site rows", ["RA-ZZA-01", 7], [r["bill"], r["rows"]])
		api.save_bill_provisional("RA-ZZA-01", X["provisional_claim"])
		api.save_bill_deductions("RA-ZZA-01", X["deductions"])
	doc = check_bill("C3", "RA-ZZA-01", A["at_submit"])
	same("C3", "It is a draft", "Draft", doc.status)

	first = frappe.db.get_value("RA Site Entry", {"town": Z("ZZA"), "entry_type": "Pipe laying", "entry_date": "2026-12-03"}, "name")
	row = dict(frappe.get_doc("RA Site Entry", first).as_dict(), length=A["correction"]["new"])
	hold = A["manual_holds"][0]
	with as_user("pmc"):
		api.save_site_entry(row, 0, A["correction"]["reason"])
		api.set_hold("RA-ZZA-01", hold["boq_item"], hold["stage_idx"], hold["qty"], hold["reason"])
	doc = check_bill("C4", "RA-ZZA-01", A["after_check"])
	same("C4", "Revisions: before, after the correction, after the hold, and the change", [3, -6555.0], [len(doc.revisions), flt(doc.revisions[-1].net_payable) - flt(doc.revisions[0].net_payable)])
	said = " / ".join(f"{x.action}: {x.note}" for x in doc.log)
	line("C4", "History has the old and new length and both reasons", "200 to 190, both reasons", said[-230:], all(s in said for s in ("200 to 190", A["correction"]["reason"], hold["reason"])))
	with as_user("bill"):
		api.set_bill("RA-ZZA-01", "final", "TEST-UTR-001, 28 Dec 2026")
	same("C4", "Status, and all rows Billed", ["Paid", {"Billed"}], [frappe.db.get_value("RA Bill", "RA-ZZA-01", "status"), _statuses(names)])
	refused("C4", "Edit the paid bill", "bill", lambda: api.save_adjustment("RA-ZZA-01", "ZZA-002", 0, 5, "x"), "not possible")
	paid = bill_lines("RA-ZZA-01")

	with as_user("bill"):
		r = api.save_variation({"ra_project": PROJECT, "title": "Variation order 1", "order_date": "2026-12-15",
			"add": [{"boq_item": "ZZA-006", "qty_change": -6, "reason": "Fewer valves"}, {"boq_item": "ZZA-005", "qty_change": 100, "rate_beyond": 365, "reason": "Longer network"}]})
	vo = frappe.get_doc("RA Variation Order", r["vo"])
	want = [(x["boq_item"], x["qty_change"], x["amount"]) for x in X["variation_1"]["items"]]
	same("C6", "Split of the pipe line and amounts", want, [(x.boq_item, flt(x.qty_change), flt(x.amount)) for x in vo.items])
	with as_user("piu"):
		api.approve_variation(vo.name)
	from ra_billing import bills as B

	c = B.load_town(Z("ZZA"))
	ap = engine.approved_qty(c["items"], c.vos)
	same("C6", "Approved: valve, pipe, pipe beyond 10%", [4.0, 550.0, 50.0], [ap[k] for k in ("ZZA-006", "ZZA-005", "ZZA-012")])
	same("C6", "RA-1 does not change", True, bill_lines("RA-ZZA-01") == paid)

	with as_user("site"):
		api.save_site_entry(X["ra2"]["entries"][0])
	with as_user("bill"):
		api.set_site_rows(frappe.get_all("RA Site Entry", filters={"town": Z("ZZA"), "status": "Submitted"}, pluck="name"), "check")
		r = api.create_bill(Z("ZZA"), "2026-12-16", "2026-12-28")
		api.save_bill_deductions("RA-ZZA-02", X["deductions"])
	doc = check_bill("C7", "RA-ZZA-02", X["ra2"]["expected"])
	found = B.check(frappe.get_doc("RA Bill", "RA-ZZA-02"))
	want = sorted(map(str, X["ra2"]["expected"]["checks"]))
	same("C7", "Checks of RA-2, with the untested pipe warning", want, sorted(str([x["level"], x["code"], x["boq_item"], x["stage_idx"]]) for x in found))
	line("C7", "Untested pipe", "21.05%, limit 20%", next((x["message"] for x in found if x["code"] == "UNTESTED"), "no warning"), any(x["code"] == "UNTESTED" for x in found))
	same("C7", "RA-2 stays a draft", "Draft", frappe.db.get_value("RA Bill", "RA-ZZA-02", "status"))


def _town_rows(town):
	return [n for d in ("RA Site Entry", "RA Measurement") for n in frappe.get_all(d, filters={"town": town}, pluck="name", limit_page_length=0)]


def _statuses(names):
	return {s for d in ("RA Site Entry", "RA Measurement") for s in frappe.get_all(d, filters={"name": ["in", names]}, pluck="status", limit_page_length=0)}


def _race(site, path, gate, out):
	"""One of two requests at the same moment, each with its own connection"""
	try:
		frappe.init(site, sites_path=path)
		frappe.connect()
		frappe.set_user(USERS["bill"])
		gate.wait(20)
		api.create_bill(Z("ZZB"), "2026-12-01", "2026-12-28", 0)
		frappe.db.commit()
		out.append("created")
	except Exception as e:
		if getattr(frappe.local, "db", None):
			frappe.db.rollback()
		out.append(f"refused, {type(e).__name__}")
	finally:
		frappe.destroy()


# ---------------------------------------------------------------- D
def part_d(X):
	with as_user("bill"):
		api.import_boq(Z("ZZB"), "test_boq_zza.csv", boq_sections())
	frappe.db.commit()
	site, path, gate, out = frappe.local.site, frappe.local.sites_path, threading.Barrier(2), []
	jobs = [threading.Thread(target=_race, args=(site, path, gate, out)) for _ in range(2)]
	[t.start() for t in jobs]
	[t.join(60) for t in jobs]
	frappe.db.rollback()  # a new look at the database after the two other connections
	same("D6", f"Two create_bill calls at the same moment ({'; '.join(sorted(out))})", 1, frappe.db.count("RA Bill", {"town": Z("ZZB")}))
	B1, tomorrow = "RA-ZZB-01", add_days(today(), 1)
	refused("D5", "Second open bill for the same town", "bill", lambda: api.create_bill(Z("ZZB"), "2026-12-01", "2026-12-28"), "still a draft")
	refused("D1", "Mark an empty bill as paid", "bill", lambda: api.set_bill(B1, "final"), "no lines")
	refused("D4", "Adjustment without a reason", "bill", lambda: api.save_adjustment(B1, "ZZB-002", 0, 10, ""), "reason")

	def too_much():
		api.save_adjustment(B1, "ZZB-002", 0, 1200, "Test")
		api.set_bill(B1, "final")

	refused("D2", "Adjustment of 1,200 on ZZB-002, then paid", "bill", too_much, "above approved 1000")

	lay = dict(X["ra1"]["entries"][1], town=Z("ZZB"), length=520)
	with as_user("bill"):
		api.save_site_rows(Z("ZZB"), [lay], 1, {"file_name": "test", "upload_type": "Pasted rows"})
		api.pull_site_data(B1)

	def block():
		api.save_rules(PROJECT, {"excess_rule": "Block"})
		api.set_bill(B1, "final")

	refused("D3", "Laying of 520 m with the rule Block, then paid", "bill", block, "above approved 500")
	h = next((h for h in frappe.get_doc("RA Bill", B1).holds if (h.boq_item, h.stage_idx) == ("ZZB-005", 2)), None)
	same("D3", "With Hold: billed, on hold", [500.0, 20.0], [flt(h.billed_qty), flt(h.hold_after)] if h else None)
	same("D3", "The rule is Hold again", "Hold", frappe.db.get_value(masters.CONTRACT, PROJECT, "excess_rule"))

	row = frappe.get_all("RA Site Entry", filters={"town": Z("ZZB")}, pluck="name")[0]
	with as_user("bill"):
		same("D7", "Same site row pulled again", 0, api.pull_site_data(B1)["rows"])
	same("D7", "Bill of the row", B1, frappe.db.get_value("RA Site Entry", row, "ra_bill"))

	good = dict(X["ra1"]["entries"][2], town=Z("ZZB"), length=11)
	count = lambda: frappe.db.count("RA Site Entry", {"town": Z("ZZB")})
	before = count()
	bad = {"dated tomorrow": (dict(lay, entry_date=tomorrow), "future"), "length 0": (dict(lay, length=0), "missing"),
		"CC length without width": (dict(lay, cc_length=5, cc_width=0, cc_depth=0.1), "all needed"),
		"CC volume above the excavation": (dict(X["ra1"]["entries"][0], depth_basis="Total with CC", length=1, cc_length=1, cc_width=2, cc_depth=2), "less than")}
	for what, (r, says) in bad.items():
		refused("D8", f"Row {what}, sent with a good row", "bill", lambda r=r: api.save_site_rows(Z("ZZB"), [good, r]), says)
	same("D8", "No row of these calls is saved", before, count())

	def edit():
		doc = frappe.get_doc("RA Bill", "RA-ZZA-01")
		doc.net_payable = 1
		doc.save()

	def edit_row():
		doc = frappe.get_doc("RA Bill Item", frappe.get_all("RA Bill Item", filters={"parent": "RA-ZZA-01"}, pluck="name")[0])
		doc.this_qty = 1
		doc.save()

	from frappe import client

	refused("D9", "Edit an approved bill as Administrator", "Administrator", edit)
	refused("D9", "Edit one line of it", "Administrator", edit_row)
	refused("D9", "Change its status by REST", "Administrator", lambda: client.set_value("RA Bill", "RA-ZZA-01", "status", "Draft"))
	refused("D9", "Delete it", "Administrator", lambda: frappe.delete_doc("RA Bill", "RA-ZZA-01"))
	refused("D9", "Delete it by REST", "Administrator", lambda: client.delete("RA Bill", "RA-ZZA-01"))
	refused("D9", "Change a billed site row", "Administrator", lambda: client.set_value("RA Site Entry", _town_rows(Z("ZZA"))[0], "length", 5))
	refused("D9", "Change an approved variation order", "Administrator", lambda: client.set_value("RA Variation Order", f"{PACK}-VO-1", "title", "x"))

	refused("D10", "Hold above the measured quantity", "pmc", lambda: api.set_hold(B1, "ZZB-005", 2, 521, "Test"), "between 0 and")
	refused("D10", "Hold without a reason", "pmc", lambda: api.set_hold(B1, "ZZB-005", 2, 5, ""), "reason")
	fix = lambda n, why: api.save_site_entry(dict(frappe.get_doc("RA Site Entry", n).as_dict(), length=510), 0, why)
	refused("D10a", "Correct a row in an open bill without a reason", "pmc", lambda: fix(row, ""), "reason")
	done = frappe.db.get_value("RA Site Entry", {"town": Z("ZZA"), "status": "Billed", "entry_type": "Pipe laying"}, "name")
	refused("D10a", "Correct a row in an approved bill", "pmc", lambda: fix(done, "Test"), "approved bill")

	big = dict(X["ra1"]["entries"][0], town=Z("ZZB"), dia=400, length=30)
	frappe.db.savepoint("d10b")
	with as_user("bill"):
		r = api.save_site_entry(big, 1)
		line("D10b", "Row of 400 mm pipe is saved with a warning", "HDPE pipe 400 mm not linked", "; ".join(r["warnings"]), any("400 mm" in w for w in r["warnings"]))
		api.pull_site_data(B1)
	refused("D10b", "Then mark the bill as paid", "bill", lambda: api.set_bill(B1, "final"), "No BOQ item linked")
	frappe.db.rollback(save_point="d10b")

	extra = dict(good, customer_name="Not To Be Stored", aadhaar_no="999988887777", status="Billed", ra_bill="RA-ZZA-01")
	with as_user("site"):
		r = api.save_site_entry(extra)
	saved = frappe.get_doc("RA Site Entry", r["name"]).as_dict()
	line("D10c", "Extra fields: name, Aadhaar, status, bill", "not stored", {k: saved.get(k) for k in ("customer_name", "aadhaar_no", "status", "ra_bill")},
		"Not To Be Stored" not in str(saved) and "999988887777" not in str(saved) and saved.status == "Submitted" and not saved.ra_bill)
	refused("D10c", "12 digit number in the remark", "site", lambda: api.save_site_entry(dict(good, length=12, remark="id 9999 8888 7777")), "Aadhaar")

	refused("D11", "Variation that makes an approved quantity negative", "bill", lambda: api.save_variation({"ra_project": PROJECT, "title": "Too low", "add": [{"boq_item": "ZZB-006", "qty_change": -11, "reason": "x"}]}), "below zero")
	refused("D12", "Import a BOQ over ZZA", "bill", lambda: api.import_boq(Z("ZZA"), "x.csv", boq_sections()), "cannot be replaced")
	refused("D13", "Clear the project while it has bills", "bill", lambda: api.delete_project(PROJECT), "cannot be cleared")

	with as_user("bill"):
		api.save_bill_deductions(B1, [{"head": "Retention money", "type": "Deduct", "percent": 5, "fixed_amount": 0, "amount": 999999}])
		api.save_adjustment(B1, "ZZB-002", 0, 2, "Test of the server amount")
	doc = frappe.get_doc("RA Bill", B1)
	same("D14", "False deduction amount is ignored", engine.r2(flt(doc.gross_amount) * 0.05), flt(doc.deductions[0].amount))
	same("D14", "Amount of the adjustment is quantity x rate", 270.0, next(flt(x.this_amount) for x in doc.items if x.source == "Adjustment"))


# ---------------------------------------------------------------- E
def _roles(user, roles):
	u = frappe.get_doc("User", user)
	u.set("roles", [{"role": r} for r in roles])
	u.flags.ignore_permissions = True
	u.save()
	frappe.clear_cache(user=user)


def part_e(X):
	waiting = frappe.get_all("RA Site Entry", filters={"town": Z("ZZB"), "status": "Submitted"}, pluck="name")
	refused("E1", "Site engineer marks a row as checked", "site", lambda: api.set_site_rows(waiting, "check"), "role")
	refused("E1", "Site engineer saves a row as checked", "site", lambda: api.save_site_entry(dict(X["ra1"]["entries"][2], town=Z("ZZB"), length=13), 1), "role")
	refused("E2", "Site engineer creates a bill", "site", lambda: api.create_bill(Z("ZZB"), "2026-12-01", "2026-12-28"), "role")
	refused("E3", "Site engineer marks a bill as paid", "site", lambda: api.set_bill("RA-ZZA-02", "final"), "role")
	refused("E4", "PMC engineer marks a bill as paid", "pmc", lambda: api.set_bill("RA-ZZA-02", "final", "x"), "role")
	refused("E5", "Accounts edits a draft bill", "acc", lambda: api.save_adjustment("RA-ZZB-01", "ZZB-002", 0, 1, "x"), "role")
	try:
		_roles(USERS["acc"], [])
		refused("E6", "User with no RA role calls get_state", "acc", lambda: api.get_state(PROJECT), "role")
	finally:
		_roles(USERS["acc"], [ROLES["acc"]])
	refused("E7", "Guest calls get_state", "Guest", lambda: api.get_state(PROJECT), "log in")
	refused("E7", "Guest calls create_bill", "Guest", lambda: api.create_bill(Z("ZZB"), "2026-12-01", "2026-12-28"), "log in")
	limit(USERS["site"], Z("ZZB"))
	try:
		with as_user("site"):
			s = api.get_state(PROJECT)
			same("E8", "Towns, rows and bills of ZZA seen by a user limited to ZZB", [[Z("ZZB")], 0, 0], [[t["id"] for t in s["towns"]], sum(r["t"] == Z("ZZA") for r in s["rows"]), sum(b["t"] == Z("ZZA") for b in s["bills"])])
			same("E8", "Bills of ZZA in the Desk list", 0, len(frappe.get_list("RA Bill", filters={"town": Z("ZZA")})))
			same("E8", "Read permission on RA-ZZA-01", False, bool(frappe.has_permission("RA Bill", "read", "RA-ZZA-01")))
		refused("E8", "Add site data in ZZA", "site", lambda: api.save_site_entry(dict(X["ra1"]["entries"][2], length=14)), "access")
	finally:
		limit(USERS["site"])
	part_lists()
	part_add()
	part_edit()
	part_book()
	part_vo()
	part_opening()
	for old in ("submit", "verify", "approve", "send_back", "pay"):
		refused("E9", f"Step of the earlier flow: {old}", "Administrator", lambda old=old: api.set_bill("RA-ZZA-02", old, "x"), "Unknown action")
	refused("E9", "Paid bill back to draft", "Administrator", lambda: api.set_bill("RA-ZZA-01", "draft", "x"), "not possible")


def check_final():
	"""Draft to Paid (final) on RA-ZZA-02 of ZZ-TEST. Everything is undone at the end."""
	RESULT.clear()
	N = "RA-ZZA-02"
	was = frappe.db.get_value("RA Bill", N, "status")
	frappe.db.savepoint("ra_final")
	try:
		if was != "Draft":
			with as_user("bill"):
				api.set_bill(N, "draft")
		same("H1", f"{N} is a draft (it was {was})", "Draft", frappe.db.get_value("RA Bill", N, "status"))
		row = frappe.get_doc("RA Site Entry", frappe.db.get_value("RA Site Entry", {"ra_bill": N}, "name")).as_dict()
		before = frappe.get_doc("RA Bill", N)
		with as_user("bill"):
			api.save_site_entry(dict(row, length=55), 0, "PMC measured 55 m")
		doc = frappe.get_doc("RA Bill", N)
		same("H2", "Net before and after the correction are in the revisions", [flt(before.net_payable), flt(doc.net_payable)], [flt(r.net_payable) for r in doc.revisions[-2:]])
		refused("H3", "Site engineer makes it final", "site", lambda: api.set_bill(N, "final"), "role")
		for old in ("submit", "verify", "approve", "pay"):
			refused("H3", f"Step of the earlier flow: {old}", "Administrator", lambda old=old: api.set_bill(N, old, "x"), "Unknown action")
		with as_user("bill"):
			api.set_bill(N, "final", "TEST-UTR")
		same("H4", "Paid, and its rows are Billed", ["Paid", {"Billed"}], [frappe.db.get_value("RA Bill", N, "status"), set(frappe.get_all("RA Site Entry", filters={"ra_bill": N}, pluck="status"))])
		refused("H5", "Change it after that", "bill", lambda: api.save_adjustment(N, "ZZA-002", 0, 5, "x"), "not possible")
		refused("H5", "Back to draft", "Administrator", lambda: api.set_bill(N, "draft"), "not possible")
		refused("H5", "Delete it", "bill", lambda: api.set_bill(N, "delete"), "not possible")
		with as_user("bill"):
			same("H6", "Next bill", "RA-ZZA-03", api.create_bill(Z("ZZA"), "2026-12-29", "2026-12-29")["bill"])
	finally:
		frappe.db.rollback(save_point="ra_final")
	same("H7", "Everything is as before", [was, 0], [frappe.db.get_value("RA Bill", N, "status"), frappe.db.count("RA Bill", {"name": "RA-ZZA-03"})])
	return {"passed": sum(r["ok"] for r in RESULT), "failed": [r["what"] for r in RESULT if not r["ok"]]}


def check_opening(lists=0):
	"""Opening balance, on a new town of ZZ - TEST. Everything is undone at the end."""
	frappe.flags.ra_test_lists = lists
	RESULT.clear()
	part_opening()
	return {"passed": sum(r["ok"] for r in RESULT), "failed": [r["what"] for r in RESULT if not r["ok"]]}


def part_opening():
	from ra_billing import bills as B

	T, sp = "ZZC", "ra_open"
	frappe.db.savepoint(sp)
	try:
		TN = in_lists(PROJECT, "Test Town C")["Test Town C"]
		with as_user("Administrator"):
			api.save_town({"name": TN, "town_code": T})
		with as_user("bill"):
			api.import_boq(TN, "test_boq_zza.csv", boq_sections())
		row = lambda n, st, q, h=0: dict(boq_item=f"{T}-{n:03d}", stage_idx=st, qty=q, hold=h, amount=999999)
		good = [row(2, 0, 900), row(3, 0, 120), row(5, 0, 300), row(5, 2, 500, 20)]
		save = lambda rows, no=4, to="2026-11-30": api.save_opening(TN, no, to, rows, [{"provisional_sum": f"{T}-PS-12", "amount": 40000}], 197700)
		refused("G1", "Site engineer enters it", "site", lambda: save(good), "role")
		refused("G1", "Same item and stage twice", "bill", lambda: save([*good, row(2, 0, 1)]), "twice")
		refused("G1", "Quantity below zero", "bill", lambda: save([row(2, 0, -1)]), "zero or more")
		refused("G1", "Stage that does not exist", "bill", lambda: save([row(2, 3, 1)]), "stage not found")
		refused("G1", "Item of another town", "bill", lambda: save([dict(good[0], boq_item="ZZB-002")]), "not found")
		refused("G1", "Date in the future", "bill", lambda: save(good, 4, add_days(today(), 1)), "future")
		refused("G1", "No quantity at all", "bill", lambda: save([]), "at least one")
		with as_user("bill"):
			name = save(good)["bill"]
		doc = frappe.get_doc("RA Bill", name)
		# 900 x 135, 120 x 545, 300 x 247.56, 500 x 61.89
		same("G2", "Number, status, works from the BOQ rates", [f"RA-{T}-04", "Imported", 292113.0], [name, doc.status, flt(doc.works_amount)])
		same("G2", "Hold and provisional claim", [20.0, 40000.0], [flt(doc.holds[0].hold_after), flt(doc.provisional[0].amount)])
		refused("G3", "A second opening balance", "bill", lambda: save(good, 5), "already has a bill")
		with as_user("bill"):
			api.delete_opening(name)
			same("G3", "It can be deleted while no other bill exists", 0, frappe.db.count("RA Bill", {"town": TN}))
			save(good)
			new = api.create_bill(TN, "2026-12-01", "2026-12-28")["bill"]
		doc = frappe.get_doc("RA Bill", new)
		same("G4", "Next bill: number and recovery of the quantity above approved", [f"RA-{T}-05", [(f"{T}-003", 0, -20.0, -10900.0, "Recovery")]], [new, bill_lines(new)])
		refused("G4", "Delete the opening balance after that", "bill", lambda: api.delete_opening(name), "already used")
		with as_user("bill"):
			vo = api.save_variation({"ra_project": PROJECT, "title": "Opening test", "add": [{"boq_item": f"{T}-005", "qty_change": 30, "reason": "Test"}]})["vo"]
		with as_user("piu"):
			api.approve_variation(vo)
		same("G5", "A variation releases the hold of the opening balance", [(f"{T}-003", 0, -20.0, -10900.0, "Recovery"), (f"{T}-005", 2, 20.0, 1237.8, "Measurement")], bill_lines(new))
		line = next(x for x in frappe.get_doc("RA Bill", new).items if x.boq_item == f"{T}-005")
		same("G5", "Previous and cumulative quantity", [500.0, 520.0], [flt(line.prev_qty), flt(line.cum_qty)])
	finally:
		frappe.db.rollback(save_point=sp)
	same("G6", "Nothing of this check is left", 0, frappe.db.count("RA Contract Town", {"short_code": T}) + frappe.db.count(masters.TOWN, {"town_name": "Test Town C"}) + frappe.db.count("RA Bill", {"town": TN}))


def check_book(lists=0):
	"""Import of a workbook, from the command line. Everything is undone, so nothing is saved."""
	frappe.flags.ra_test_lists = lists
	RESULT.clear()
	part_book()
	return {"passed": sum(r["ok"] for r in RESULT), "failed": [r["what"] for r in RESULT if not r["ok"]]}


def part_book():
	"""The BOQ of two towns from one workbook"""
	site, codes = "ZZ - BOOK", ("ZZP", "ZZQ")
	frappe.db.savepoint("ra_lists")
	try:
		T = in_lists(site, "Test ZZP", "Test ZZQ")
		ids = [T["Test ZZP"], T["Test ZZQ"]]
		town = lambda n, **k: {"name": ids[n], "town_code": codes[n], "contract_value": 3339080, "om_value": 250000, "asset_value": 50000, "sections": boq_sections(), **k}
		new = lambda *t, **k: {"project": site, "client": "Test client", "source": "test.xlsx", "towns": list(t), **k}
		left = lambda: [frappe.db.count(d, {"town": ["in", ids]}) for d in ("RA Contract Town", "RA BOQ Item", "RA Provisional Sum")]
		bad = boq_sections()
		bad[0]["items"][0]["rate"] = 0
		refused("I1", "Site engineer: BOQ from a workbook", "site", lambda: api.import_project(new(town(0))), "role")
		refused("I2", "One wrong rate in the second town", "bill", lambda: api.import_project(new(town(0), town(1, sections=bad))), "rate missing")
		same("I2", "Then nothing at all is saved", [0, 0, 0], left())
		refused("I2", "The same code for two towns", "bill", lambda: api.import_project(new(town(0), town(1, town_code="ZZP"))), "already in use")
		refused("I2", "The same town twice", "bill", lambda: api.import_project(new(town(0), town(0))), "chosen twice")
		refused("I2", "No town", "bill", lambda: api.import_project(new()), "at least one town")
		with as_user("bill"):
			r = api.import_project(new(town(0), town(1)))
		same("I3", "Two towns with work items and provisional sums", [{"town": c, "items": 11, "provisional": 1} for c in ids], r["towns"])
		same("I3", "Rows, items and provisional sums", [2, 22, 2], left())
		same("I3", "Codes are in the item numbers, not the record of the town", ["ZZP-001", "ZZQ-PS-12"], [frappe.get_all("RA BOQ Item", filters={"town": ids[0]}, pluck="name", order_by="name")[0], frappe.db.get_value("RA Provisional Sum", {"town": ids[1]}, "name")])
		same("I3", "Value of the project", 6678160.0, next(p["value"] for p in api.get_projects() if p["id"] == site))
		same("I3", "Amount of the BOQ", 2939080.0, engine.r2(sum(flt(i.original_qty) * flt(i.rate) for i in frappe.get_all("RA BOQ Item", filters={"town": ids[1]}, fields=["original_qty", "rate"], limit_page_length=0))))
		again = lambda **k: {"project": site, "source": "again.xlsx", "towns": [{"name": ids[0], "sections": boq_sections(), "contract_value": 1, **k}]}
		refused("I4", "BOQ is there, replace not said", "bill", lambda: api.import_project(again()), "already has a BOQ")
		if Z("ZZA"):
			refused("I4", "A town of another project", "bill", lambda: api.import_project({"project": site, "towns": [{"name": Z("ZZA"), "sections": boq_sections(), "replace": 1}]}), "is a town of")
			refused("I4", "A town with bills", "bill", lambda: api.import_project({"project": PROJECT, "towns": [{"name": Z("ZZA"), "sections": boq_sections(), "replace": 1}]}), "cannot be replaced")
		with as_user("bill"):
			r = api.import_project(again(replace=1))
		same("I5", "Billing engineer replaces an unused BOQ", [{"town": ids[0], "items": 11, "provisional": 1}], r["towns"])
		same("I5", "The typed contract value stays", 3339080.0, flt(masters.row_of(ids[0]).contract_value))
		same("I5", "No double items", [2, 22, 2], left())
		with as_user("bill"):
			api.save_links(ids[0], {"cc": "-"})
			same("I6", "A linked quantity belongs to its town only", [{"cc": "-"}, {}], [t["links"] for t in api.get_state(site)["towns"]])
			api.delete_town(ids[0])
		same("I6", "BOQ of one town removed, the town is still in the list", [[1, 11, 1], 2], [left(), len(masters.towns(project=site))])
		with as_user("bill"):
			s = api.delete_project(site)["state"]
		same("I6", "Project cleared, it is still there with both towns", [[0, 0, 0], False, 2, 0], [left(), bool(frappe.db.exists(masters.CONTRACT, site)), len(s["towns"]), len(s["lines"])])
	finally:
		frappe.db.rollback(save_point="ra_lists")
	same("I7", "Nothing of this check is left", [0, 0], [frappe.db.count(masters.CONTRACT, {"name": site}), frappe.db.count(masters.PROJECT, {"name": site})])


def check_lists(lists=0):
	"""Projects and towns come from the shared lists. Everything is undone, so nothing is saved."""
	frappe.flags.ra_test_lists = lists
	RESULT.clear()
	part_lists()
	return {"passed": sum(r["ok"] for r in RESULT), "failed": [r["what"] for r in RESULT if not r["ok"]]}


def part_lists():
	frappe.db.savepoint("ra_shared")
	one, two, three = "ZZ - LIST 1", "ZZ - LIST 2", "ZZ - LIST 3"
	who = USERS["bill"]
	try:
		A, B2 = in_lists(one, "Test North", "Test South"), in_lists(two, "Test East")
		in_lists(three)
		count = lambda: [frappe.db.count(masters.PROJECT), frappe.db.count(masters.TOWN)]
		before, names = count(), lambda p: [t["name"] for t in p["towns"]]
		with as_user("bill"):
			seen = {p["id"]: p for p in api.get_projects()}
			s = api.get_state(one)
		same("K1", "Every project of the list is there without any billing record, each with its own towns", [["Test North", "Test South"], ["Test East"]], [names(seen[one]), names(seen[two])])
		same("K1", "A project without towns is there too", [[], []], [names(seen[three]), api.get_state(three)["towns"]])
		same("K1", "It opens empty, with the usual rules", [one, ["Test North", "Test South"], 0, 0, "hold", 0.4, 5], [s["cp"], names(s), len(s["lines"]), len(s["bills"]), s["projects"][0]["set"]["over"], s["projects"][0]["set"]["rdt"], len(s["projects"][0]["ded"])])
		same("K1", "Looking at it saves nothing", 0, frappe.db.count(masters.CONTRACT, {"name": ["in", [one, two, three]]}))
		book = lambda **k: {"project": one, "source": "t.xlsx", "towns": [{"name": A["Test North"], "sections": boq_sections()}], **k}
		for what, call, says in (
			("a typed project name", lambda: api.save_project({"name": one, "title": "My project"}), "cannot be typed"),
			("a typed project name in a BOQ upload", lambda: api.import_project(book(title="My project")), "cannot be typed"),
			("a project that is not in the list", lambda: api.import_project(book(project="My project")), "from the list"),
			("no project", lambda: api.import_project(book(project="")), "from the list"),
			("a typed town name", lambda: api.import_project(book(towns=[{"town_name": "My town", "sections": boq_sections()}])), "cannot be typed"),
			("a town name in place of its record", lambda: api.import_project(book(towns=[{"name": "Test North", "sections": boq_sections()}])), "from the list"),
			("no town", lambda: api.import_project(book(towns=[{"sections": boq_sections()}])), "from the list"),
			("a town of another project", lambda: api.import_project(book(towns=[{"name": B2["Test East"], "sections": boq_sections()}])), "is a town of"),
		):
			refused("K2", f"BOQ or project with {what}", "Administrator", call, says)
		same("K2", "Then nothing is saved", 0, frappe.db.count(masters.CONTRACT, {"name": one}))
		with as_user("bill"):
			s = api.import_project(book())["state"]
		same("K3", "Names from the list, codes made from them", [one, "ZZ-LIST 1", "Test North", "TES", ""], [s["projects"][0]["title"], s["projects"][0]["code"], s["towns"][0]["name"], s["towns"][0]["c"], s["towns"][1]["c"]])
		same("K3", "Nothing is added to the shared lists", before, count())
		with as_user("bill"):
			vo = api.save_variation({"ra_project": one, "title": "x", "add": [{"boq_item": "TES-005", "qty_change": 5}]})["vo"]
			bill = api.create_bill(A["Test North"], "2026-12-01", "2026-12-15")["bill"]
		same("K3", "Readable numbers of an order and a bill", ["ZZ-LIST 1-VO-1", "RA-TES-01"], [vo, bill])
		refused("K4", "A new name for the town", "Administrator", lambda: api.save_town({"name": A["Test North"], "town_name": "Other"}), "cannot be typed")
		refused("K4", "Another code after the BOQ is loaded", "Administrator", lambda: api.save_town({"name": A["Test North"], "town_code": "ZZN"}), "cannot change")
		refused("K5", "In Desk: a contract for a typed project", "Administrator", lambda: frappe.get_doc({"doctype": masters.CONTRACT, "site_project": "Typed"}).insert(), "")
		refused("K5", "In Desk: a BOQ item with a typed town", "Administrator", lambda: frappe.get_doc({"doctype": "RA BOQ Item", "item_code": "ZZN-001", "town": "Typed", "item_name": "x", "uom": "m", "rate": 1, "original_qty": 1, "milestone_template": "Full"}).insert(), "")
		frappe.db.set_value(masters.TOWN, A["Test South"], "town_name", "Test Far South")
		with as_user("bill"):
			same("K6", "A name that is changed in the list is changed here", ["Test Far South", "Test North"], sorted(names(api.get_state(one))))
		from frappe.model.rename_doc import rename_doc

		rename_doc(masters.PROJECT, one, "ZZ - LIST 9", force=True, show_alert=False)
		one = "ZZ - LIST 9"
		with as_user("bill"):
			s = api.save_rules(one, {"road_deduction": 0.3})["state"]
		same("K6", "A project that is renamed in the list keeps its contract, order and bill", [one, one, 0.3, 11, 1, 1, 1], [s["cp"], s["projects"][0]["title"], s["projects"][0]["set"]["rdt"], len(s["lines"]), len(s["vos"]), len(s["bills"]), frappe.db.count(masters.CONTRACT, {"site_project": one})])
		limit(who, A["Test North"])
		with as_user("bill"):
			same("K7", "User Permission for one town: projects and towns", [(one, ["Test North"])], [(p["id"], names(p)) for p in api.get_projects()])
			same("K7", "User Permission for one town: towns of the project", ["Test North"], names(api.get_state(one)))
		refused("K7", "The other town", "bill", lambda: api.import_boq(A["Test South"], "t.csv", boq_sections()), "access")
		refused("K7", "Another project", "bill", lambda: api.get_state(two), "access")
		refused("K7", "A change for the whole project", "bill", lambda: api.save_rules(one, {"road_deduction": 0.3}), "every town")
		with as_user("pmc"):
			same("K7", "Another user still sees both", 2, len(api.get_state(one)["towns"]))
	finally:
		frappe.db.rollback(save_point="ra_shared")
		frappe.clear_cache(user=who)
	same("K8", "Nothing of this check is left", [0, 0, 0], [frappe.db.count(masters.PROJECT, {"name": ["in", ["ZZ - LIST 1", two, three, "ZZ - LIST 9"]]}), frappe.db.count(masters.CONTRACT, {"name": ["in", ["ZZ - LIST 1", "ZZ - LIST 9"]]}), frappe.db.count("User Permission", {"user": who})])
	old = [d for d in ("RA Project", "RA Town", "RA Project Deduction", "RA Town Link", "RA Town User") if frappe.db.exists("DocType", d)]
	import pathlib

	here = pathlib.Path(__file__).parent
	names = tuple(a + b for a, b in (("RA Pro", "ject"), ("RA To", "wn")))
	found = [str(p.relative_to(here)) for p in here.rglob("*") if p.suffix in (".py", ".json", ".js", ".txt") and p.name not in ("testing.py", "shared_lists.py") and any(n in p.read_text(encoding="utf-8") for n in names)]
	same("K9", "The two old record types are gone, and nothing names them", [[], []], [old, found])


def check_add():
	"""Adding is for admins. Every call here is refused and undone, so nothing is saved. Needs ZZ-TEST."""
	RESULT.clear()
	part_add()
	return {"passed": sum(r["ok"] for r in RESULT), "failed": [r["what"] for r in RESULT if not r["ok"]]}


def part_add():
	item = {"town": Z("ZZB"), "boq_no": "99", "section": "Test", "item_name": "Test item", "uom": "Nos", "original_qty": 1, "rate": 10}
	for who in ("bill", "site"):
		says = "admin" if who == "bill" else "role"
		refused("E10", f"{who}: add a BOQ item", who, lambda: api.save_boq_item(item), says)
		refused("E10", f"{who}: add a provisional sum", who, lambda: api.save_provisional_sum({"town": Z("ZZB"), "description": "New", "provision": 10}), says)
	frappe.db.savepoint("ra_add")
	with as_user("Administrator"):
		new = api.save_boq_item(item)["item"]
	same("E10", "Admin can add a BOQ item", "ZZB-012", new)
	with as_user("bill"):
		api.save_boq_item(dict(item, name=new, rate=12))
	same("E10", "Billing engineer can still edit it", 12.0, flt(frappe.db.get_value("RA BOQ Item", new, "rate")))
	frappe.db.rollback(save_point="ra_add")
	same("E10", "Nothing of this check is left", 0, frappe.db.count("RA BOQ Item", {"name": "ZZB-012"}))


def check_edit(lists=0):
	"""Changes of the BOQ after the upload. Everything is undone, so nothing is saved."""
	frappe.flags.ra_test_lists = lists
	RESULT.clear()
	part_edit()
	return {"passed": sum(r["ok"] for r in RESULT), "failed": [r["what"] for r in RESULT if not r["ok"]]}


def part_edit():
	site, sp = "ZZ - EDIT", "ra_edit"
	frappe.db.savepoint(sp)
	try:
		town = in_lists(site, "Test Edit")["Test Edit"]
		get = lambda n, f="rate", d="RA BOQ Item": flt(frappe.db.get_value(d, f"ZZE-{n}", f))
		value = lambda: flt(masters.row_of(town).contract_value)
		edit = lambda n, **k: api.save_boq_item({"name": f"ZZE-{n}", **k})
		total = engine.r2(1500 + sum(flt(x["qty"]) * flt(x["rate"]) for s in boq_sections() for x in s["items"]))
		with as_user("bill"):
			api.import_project({"project": site, "towns": [{"name": town, "town_code": "ZZE", "om_value": 1000, "asset_value": 500, "contract_value": total, "sections": boq_sections()}]})
			start = value()
			edit("002", item_name="Excavation, new text", description="Long text", boq_no="2.a", uom="cum", original_qty=900, rate=140)
		doc = frappe.get_doc("RA BOQ Item", "ZZE-002")
		same("L1", "Number, text, unit, quantity and rate can be changed", ["2.a", "Excavation, new text", "Long text", "cum", 900.0, 140.0], [doc.boq_no, doc.item_name, doc.description, doc.uom, flt(doc.original_qty), flt(doc.rate)])
		# 1000 x 135 becomes 900 x 140
		same("L1", "The contract value follows", engine.r2(start - 135000 + 126000), value())
		with as_user("bill"):
			edit("003", item_name="Only the text")
		same("L1", "What is not sent stays", [545.0, 100.0, "Full"], [get("003"), get("003", "original_qty"), frappe.db.get_value("RA BOQ Item", "ZZE-003", "milestone_template")])
		for what, call, says in (("rate zero", lambda: edit("003", rate=0), "above zero"), ("quantity zero", lambda: edit("003", original_qty=0), "above zero"), ("rate that is a word", lambda: edit("003", rate="abc"), "not a number"),
			("no description", lambda: edit("003", item_name=""), "description"), ("an item that is not there", lambda: edit("999", rate=5), "not found")):
			refused("L2", f"BOQ change: {what}", "bill", call, says)
		refused("L2", "BOQ change by a site engineer", "site", lambda: edit("003", rate=5), "role")
		with as_user("bill"):
			api.save_provisional_sum({"name": "ZZE-PS-12", "description": "Payments", "provision": 120000})
		same("L3", "Provisional sum, and the contract value with it", [120000.0, engine.r2(start - 9000 + 20000)], [get("PS-12", "provision", "RA Provisional Sum"), value()])

		with as_user("bill"):
			first = api.save_variation({"ra_project": site, "title": "One", "add": [{"boq_item": "ZZE-006", "qty_change": -4}, {"boq_item": "ZZE-005", "qty_change": 100, "rate_beyond": 365}]})["vo"]
		with as_user("piu"):
			api.approve_variation(first)
		with as_user("bill"):
			draft = api.save_variation({"ra_project": site, "title": "Two", "add": [{"boq_item": "ZZE-006", "qty_change": 2}]})["vo"]
			edit("006", rate=9000)
		amount = lambda vo: next(flt(x.amount) for x in frappe.get_doc("RA Variation Order", vo).items if x.boq_item == "ZZE-006")
		same("L4", "A new rate goes into the approved and the draft order", [-36000.0, 18000.0, "Approved", "Draft"], [amount(first), amount(draft), *(frappe.db.get_value("RA Variation Order", v, "status") for v in (first, draft))])
		refused("L4", "BOQ quantity below what an approved order takes out", "bill", lambda: edit("006", original_qty=3), "take out 4")
		refused("L4", "BOQ quantity of an item with a second rate", "bill", lambda: edit("005", original_qty=400), "second rate")
		refused("L4", "Quantity of an item that an order made", "bill", lambda: edit("012", original_qty=400), "comes from a variation")

		with as_user("bill"):
			api.save_measurement({"town": town, "boq_item": "ZZE-003", "stage_idx": 0, "qty": 30, "measurement_date": "2026-12-02", "zone": "1"}, 1)
			bill = api.create_bill(town, "2026-12-01", "2026-12-15")["bill"]
			edit("003", rate=600, original_qty=20)
		doc = frappe.get_doc("RA Bill", bill)
		same("L5", "A draft bill follows: 20 of 30 at the new rate, 10 on hold", [[("ZZE-003", 0, 20.0, 12000.0, "Measurement")], 10.0, 12000.0], [bill_lines(bill), flt(doc.holds[0].hold_after), flt(doc.works_amount)])
		same("L5", "Its history tells what changed", True, any("rate 545 to 600" in (x.note or "") and "quantity 100 to 20" in x.note for x in doc.log))
		refused("L5", "Payment stages after the first measurement", "bill", lambda: edit("003", milestone_template="Pipe"), "already used")
		refused("L5", "In Desk: rate of an item that is in use", "Administrator", lambda: _desk_rate("ZZE-003", 1), "RA Billing page")
		with as_user("bill"):
			api.set_item_royalty("ZZE-003", 100)
		same("L5", "Royalty in a draft bill", 10000.0, flt(frappe.db.get_value("RA Bill", bill, "works_amount")))
		with as_user("bill"):
			api.set_bill(bill, "final", "T-1")
		for f, v in (("rate", 610), ("original_qty", 90), ("uom", "m")):
			refused("L6", f"Paid bill: {f}", "bill", lambda f=f, v=v: edit("003", **{f: v}), "paid bill")
		refused("L6", "Paid bill: royalty", "bill", lambda: api.set_item_royalty("ZZE-003", 5), "paid bill")
		with as_user("bill"):
			edit("003", item_name="Spelling corrected", rate=600, original_qty=20)
		same("L6", "The text can still be corrected, the paid bill keeps its amount", ["Spelling corrected", 10000.0], [frappe.db.get_value("RA BOQ Item", "ZZE-003", "item_name"), flt(frappe.db.get_value("RA Bill", bill, "works_amount"))])
		with as_user("bill"):
			api.save_town({"name": town, "contract_value": 5000000, "om_value": 1000, "asset_value": 500})
			edit("002", rate=150)
		same("L7", "A contract value that a person typed is left alone", 5000000.0, value())
	finally:
		frappe.db.rollback(save_point=sp)
	same("L8", "Nothing of this check is left", [0, 0], [frappe.db.count(masters.PROJECT, {"name": site}), frappe.db.count("RA Contract Town", {"short_code": "ZZE"})])


def _desk_rate(name, rate):
	doc = frappe.get_doc("RA BOQ Item", name)
	doc.rate = rate
	doc.save()


def check_vo():
	"""A variation order from a sheet, on ZZ-TEST. Everything is undone at the end."""
	RESULT.clear()
	part_vo()
	return {"passed": sum(r["ok"] for r in RESULT), "failed": [r["what"] for r in RESULT if not r["ok"]]}


def part_vo():
	count = lambda: [frappe.db.count(d) for d in ("RA BOQ Item", "RA Variation Order", "RA Variation Item")]
	before = count()
	frappe.db.savepoint("ra_vo")
	try:
		new = {"town": Z("ZZB"), "item_name": "Distribution System Pipes, 140 mm Dia 6 kg/Sq.cm pipes", "description": "Distribution System Pipes Providing, Laying HDPE", "uom": "m",
			"rate": 512.4321, "qty_change": 100.5, "beyond_qty": 20, "rate_beyond": 566.7893, "like": "ZZB-005", "reason": "Design"}
		with as_user("bill"):
			vo = api.save_variation({"ra_project": PROJECT, "title": "From a sheet", "reference": "T/1", "source": "sheet.xlsx", "add": [
				{"boq_item": "ZZB-005", "qty_change": 7, "beyond_qty": 25, "rate_beyond": 300.1234, "reason": "Design"},
				{"boq_item": "ZZB-005", "qty_change": 0, "beyond_qty": 5, "rate_beyond": 300.1234}, {"boq_item": "ZZB-002", "qty_change": -3}, new]})["vo"]
		doc = frappe.get_doc("RA Variation Order", vo)
		item = lambda code: frappe.db.get_value("RA BOQ Item", code, ["rate", "rate_slab", "base_item", "section_code", "milestone_template", "is_non_boq", "town"], as_dict=True)
		code = [x.boq_item for x in doc.items]
		rate = [flt(item(c).rate) for c in code]
		same("J1", "Lines, quantities and one item for each rate", [6, [7, 25, 5, -3, 100.5, 20], True], [len(code), [flt(x.qty_change) for x in doc.items], code[1] == code[2]])
		same("J1", "Rates of the sheet", [300.1234, 512.4321, 566.7893], [rate[1], rate[4], rate[5]])
		same("J1", "Amount is quantity x rate", round(sum(round(flt(x.qty_change) * r, 2) for x, r in zip(doc.items, rate, strict=True)), 2), round(sum(flt(x.amount) for x in doc.items), 2))
		a, b, c = item(code[1]), item(code[4]), item(code[5])
		same("J2", "Beyond 10% belongs to its base item", [("Beyond 10%", "ZZB-005"), ("Up to 10%", None), ("Beyond 10%", code[4])], [(x.rate_slab, x.base_item or None) for x in (a, b, c)])
		same("J2", "A new item has the section of its neighbour and the stages of a pipe", [item("ZZB-005").section_code, "Pipe", 1], [b.section_code, b.milestone_template, b.is_non_boq])
		same("J2", "Draft, with the name of the file", ["Draft", "sheet.xlsx", "T/1"], [doc.status, doc.source_file, doc.reference])
		refused("J3", "Quantity beyond 10% without a rate", "bill", lambda: api.save_variation({"name": vo, "add": [{"boq_item": "ZZB-005", "qty_change": 1, "beyond_qty": 5}]}), "above zero")
		refused("J3", "More taken out than approved: nothing is saved", "bill", lambda: api.save_variation({"ra_project": PROJECT, "title": "x", "add": [new, {"boq_item": "ZZB-006", "qty_change": -999}]}), "below zero")
		refused("J3", "Item of another project", "bill", lambda: api.save_variation({"name": vo, "add": [{"boq_item": "XYZ-001", "qty_change": 1}]}), "not an item")
		refused("J3", "Site engineer uploads a variation", "site", lambda: api.save_variation({"ra_project": PROJECT, "title": "x", "add": [new]}), "role")
		with as_user("bill"):
			api.delete_variation(vo)
		same("J4", "Deleting the draft removes the items it made", before, count())
	finally:
		frappe.db.rollback(save_point="ra_vo")
	same("J5", "Nothing of this check is left", before, count())


def disable_users():
	"""After the checks in the browser"""
	for email in USERS.values():
		if frappe.db.exists("User", email):
			frappe.db.set_value("User", email, "enabled", 0)
			frappe.clear_cache(user=email)
	frappe.db.commit()
	print("Test users disabled")
