# Copyright (c) 2026, DUX Digitech. All rights reserved.
"""Between the database and engine.py: loads a town, rebuilds its open bill, keeps the history of a bill"""
import re

import frappe
from frappe import _
from frappe.utils import flt, now, now_datetime

from ra_billing import engine, guard, masters
from ra_billing.guard import LOCKED_BILL, OPEN_BILL
from ra_billing.rows import role_name

LINK_KEY = re.compile("(" + "|".join(engine.PIPES) + r"|F)\d+(\.\d+)?")
ITEM_FIELDS = ["name as item_code", "town", "section_code", "section", "boq_no", "item_name", "description", "uom", "original_qty", "rate",
	"rate_slab", "is_non_boq", "base_item", "royalty_rate", "milestone_template", "stages_assumed"]
ENTRY_SKIP = ("naming_series", "upload")


def templates():
	out = {t.name: {"rate_method": t.rate_method, "stages": []} for t in frappe.get_all("RA Milestone Template", fields=["name", "rate_method"], limit_page_length=0)}
	for s in frappe.get_all("RA Milestone Stage", filters={"parenttype": "RA Milestone Template"}, fields=["parent", "stage_name", "percent"], order_by="parent, idx", limit_page_length=0):
		if s.parent in out:
			out[s.parent]["stages"].append([s.stage_name, flt(s.percent)])
	return out


def children(doctype, parents, fields, parenttype):
	"""{parent: [rows]}"""
	out = {p: [] for p in parents}
	if parents:
		for r in frappe.get_all(doctype, filters={"parent": ["in", list(parents)], "parenttype": parenttype}, fields=["parent", *fields], order_by="parent, idx", limit_page_length=0):
			out[r.parent].append(r)
	return out


def load_bills(filters):
	"""Bills with their rows, in the shape of the engine"""
	bills = frappe.get_all("RA Bill", filters=filters, order_by="town, ra_no", limit_page_length=0, fields=[
		"name", "town", "ra_no", "label", "is_opening", "period_from", "period_to", "status", "approved_after_vo", "recover_excess",
		"include_provisional", "payment_reference", "owner", "works_amount", "net_payable"])
	names = [b.name for b in bills]
	items = children("RA Bill Item", names, ["boq_item", "stage_idx", "this_qty", "this_amount", "source", "reason", "approved_qty"], "RA Bill")
	holds = children("RA Bill Hold", names, ["boq_item", "stage_idx", "hold_before", "measured_qty", "billed_qty", "hold_after", "manual_qty", "manual_reason", "manual_by"], "RA Bill")
	prov = children("RA Bill Provisional", names, ["provisional_sum", "amount"], "RA Bill")
	ded = children("RA Bill Deduction", names, ["head", "type", "percent", "fixed_amount", "amount"], "RA Bill")
	for b in bills:
		b["items"], b["holds"], b["provisional"], b["deductions"] = items[b.name], holds[b.name], prov[b.name], ded[b.name]
	return bills


def load_vos(project, codes=None):
	"""Variation orders of a project. codes: keep only the lines of these items"""
	vos = frappe.get_all("RA Variation Order", filters={"ra_project": project}, order_by="vo_no", limit_page_length=0,
		fields=["name", "vo_no", "title", "reference", "order_date", "status", "source_file"])
	rows = children("RA Variation Item", [v.name for v in vos], ["boq_item", "qty_change", "amount", "reason"], "RA Variation Order")
	for v in vos:
		v["items"] = [x for x in rows[v.name] if codes is None or x.boq_item in codes]
	return vos


def link_dict(town):
	return {x.link_key: "-" if x.do_not_bill else x.boq_item
		for x in frappe.get_all("RA Contract Link", filters={"town": town, "parenttype": masters.CONTRACT}, fields=["link_key", "boq_item", "do_not_bill"], limit_page_length=0)}


def load_town(town):
	"""Everything the engine needs for one town"""
	project = masters.project_of(town)
	rules = masters.rules(project)
	items = frappe.get_all("RA BOQ Item", filters={"town": town}, fields=ITEM_FIELDS, order_by="name", limit_page_length=0)
	return frappe._dict(
		town=town, project=rules, items=items, by={i.item_code: i for i in items},
		vos=load_vos(project, {i.item_code for i in items}),
		bills=load_bills({"town": town, "status": ["in", LOCKED_BILL]}),
		tpl=templates(), links=link_dict(town),
	)


def entries_of(bill):
	fields = [f.fieldname for f in frappe.get_meta("RA Site Entry").fields if f.fieldname not in ENTRY_SKIP and f.fieldtype not in ("Section Break", "Column Break")]
	return frappe.get_all("RA Site Entry", filters={"ra_bill": bill}, fields=["name", *fields], order_by="entry_date, name", limit_page_length=0)


def measurements_of(bill):
	return frappe.get_all("RA Measurement", filters={"ra_bill": bill}, fields=["name", "boq_item", "stage_idx", "qty"], order_by="measurement_date, name", limit_page_length=0)


# ---------------------------------------------------------------- the open bill
def as_engine(doc):
	d = lambda rows, *f: [{k: r.get(k) for k in f} for r in rows]
	return dict(
		name=doc.name, town=doc.town, ra_no=int(doc.ra_no), status=doc.status, recover_excess=int(doc.recover_excess or 0),
		include_provisional=int(doc.include_provisional or 0),
		items=d(doc.items, "boq_item", "stage_idx", "this_qty", "this_amount", "source", "reason"),
		holds=d(doc.holds, "boq_item", "stage_idx", "hold_before", "measured_qty", "billed_qty", "hold_after", "manual_qty"),
		manual_holds=[dict(boq_item=h.boq_item, stage_idx=h.stage_idx, qty=flt(h.manual_qty), reason=h.manual_reason, by=h.manual_by)
			for h in doc.holds if flt(h.manual_qty) > 0],
		provisional=d(doc.provisional, "provisional_sum", "amount"),
		deductions=d(doc.deductions, "head", "type", "percent", "fixed_amount"),
	)


def open_bill(town):
	return frappe.db.get_value("RA Bill", {"town": town, "status": ["in", OPEN_BILL]}, "name")


def rebuild(doc, manual=None, town=None):
	"""Calculates an open bill again from its site rows. Does not save. manual replaces the holds set by a person."""
	if doc.status not in OPEN_BILL:
		frappe.throw(_("{0} is locked").format(doc.name))
	c = town or load_town(doc.town)
	b = as_engine(doc)
	if manual is not None:
		b["manual_holds"] = manual
	r = engine.build_bill(b, c["items"], c.vos, c.bills, entries_of(doc.name), measurements_of(doc.name), c.tpl, c.links,
		rule=c.project.excess_rule or "Hold", road_deduction=flt(c.project.road_deduction))
	by_hand = {(m["boq_item"], int(m["stage_idx"])): m for m in b["manual_holds"]}
	stage = lambda code, n: c.tpl[c.by[code].milestone_template]["stages"][n][0]

	doc.set("items", [])
	for x in r["items"]:
		if x["source"] == "Adjustment":
			x["this_amount"] = engine.line_amount(c.by[x["boq_item"]], x["stage_idx"], x["this_qty"], c.tpl)
		doc.append("items", dict(x, stage_name=stage(x["boq_item"], x["stage_idx"])))
	doc.set("holds", [])
	seen = set()
	for h in r["holds"]:
		k = (h["boq_item"], h["stage_idx"])
		seen.add(k)
		m = by_hand.get(k) or {}
		doc.append("holds", dict(h, stage_name=stage(*k), hold_amount=engine.hold_value(c["items"], *k, h["hold_after"], c.tpl),
			manual_reason=m.get("reason"), manual_by=m.get("by")))
	# a hold set by a person stays on record while its rows are out of the bill
	for k, m in by_hand.items():
		if k not in seen:
			doc.append("holds", dict(boq_item=k[0], stage_idx=k[1], stage_name=stage(*k), hold_before=0, measured_qty=0, billed_qty=0,
				hold_after=0, hold_amount=0, manual_qty=m["qty"], manual_reason=m.get("reason"), manual_by=m.get("by")))
	set_figures(doc, c)
	set_money(doc)
	doc.unlinked = r["unlinked"]
	return doc


def set_figures(doc, c, max_vo=None):
	"""Approved, previous and cumulative figures of each line"""
	ap, prev = engine.approved_qty(c["items"], c.vos, max_vo), engine.previous(c.bills, doc.town, int(doc.ra_no))
	total = {}
	for x in doc.items:
		q, a = total.get((x.boq_item, x.stage_idx), (0.0, 0.0))
		total[(x.boq_item, x.stage_idx)] = (q + flt(x.this_qty), a + flt(x.this_amount))
	for x in doc.items:
		k = (x.boq_item, x.stage_idx)
		pq, pa = prev.get(k, (0.0, 0.0))
		x.approved_qty = ap[x.boq_item]
		x.stage_rate = engine.stage_rate(c.by[x.boq_item], x.stage_idx, c.tpl)
		x.prev_qty, x.prev_amount = pq, pa
		x.cum_qty, x.cum_amount = engine.r4(pq + total[k][0]), engine.r2(pa + total[k][1])


def set_money(doc):
	m = engine.money(as_engine(doc))
	for d, r in zip(doc.deductions, m["rows"], strict=True):
		d.amount = r["amount"]
	doc.works_amount, doc.provisional_amount, doc.gross_amount = m["works"], m["provisional"], m["gross"]
	doc.total_deductions, doc.total_additions, doc.net_payable = m["deductions"], m["additions"], m["net"]
	doc.in_words = f"Rupees {engine.in_words(m['net'])} only"
	return m


def rebuild_open(towns, action=None, note=None):
	"""Rebuilds and saves the open bill of each town"""
	for t in towns:
		name = open_bill(t)
		if name:
			doc = rebuild(frappe.get_doc("RA Bill", name))
			if action:
				log(doc, action, note)
			guard.save(doc)


def check(doc, town=None):
	"""Rebuilds the bill in memory and runs the checks of the engine"""
	c = town or load_town(doc.town)
	rebuild(doc, town=c)
	b = as_engine(doc)
	sums = frappe.get_all("RA Provisional Sum", filters={"town": doc.town}, fields=["name", "provision"], limit_page_length=0)
	return engine.check_bill(b, c["items"], c.vos, c.bills, c.tpl, sums, [role_name(r) for r in doc.unlinked],
		engine.untested_percent(b, c["items"], c.bills), flt(c.project.untested_limit))


def stop_on_errors(doc, town=None):
	found = check(doc, town)
	errors = [x for x in found if x["level"] == "error"]
	if errors:
		names = {i["item_code"]: i["item_name"] for i in frappe.get_all("RA BOQ Item", filters={"name": ["in", [x["boq_item"] for x in errors if x["boq_item"]] or [""]]}, fields=["name as item_code", "item_name"])}
		frappe.local.response["checks"] = found
		guard.stop([f"{x['boq_item']} {names.get(x['boq_item'], '')}: {x['message']}" if x["boq_item"] else x["message"] for x in errors],
			_("The bill has errors"))
	return found


def log(doc, action, note=None):
	doc.append("log", dict(at=now_datetime(), by_user=frappe.session.user, action=action[:140], note=(f"{action}. " if len(action) > 140 else "") + (note or "")))


def add_revision(doc, stage):
	"""Only when the works or net amount has changed since the last revision"""
	last = doc.revisions[-1] if doc.revisions else None
	if last and abs(flt(last.works_amount) - flt(doc.works_amount)) < 0.005 and abs(flt(last.net_payable) - flt(doc.net_payable)) < 0.005:
		return
	doc.append("revisions", dict(revision_no=(int(last.revision_no) + 1) if last else 0, at=now_datetime(), by_user=frappe.session.user,
		stage=stage, works_amount=doc.works_amount, net_payable=doc.net_payable))


# ---------------------------------------------------------------- locks
def _lock(doctype, name):
	"""One writer at a time. The row lock waits for the other request. If that request changed something, this
	transaction still sees the old data, so it stops instead of working on old figures."""
	fresh = frappe.db.get_value(doctype, name, "modified", for_update=True)
	if fresh != frappe.db.get_value(doctype, name, "modified"):
		frappe.throw(_("Somebody else changed this just now. Refresh the page and try again"), frappe.TimestampMismatchError)
	frappe.db.set_value(doctype, name, "modified", now(), update_modified=False)


def lock_town(town):
	_lock("RA Contract Town", masters.ensure_town(town).name)


def lock_project(project):
	name = masters.contract(project).name
	_lock(masters.CONTRACT, name)
	for n in sorted(frappe.get_all("RA Contract Town", filters={"parent": name, "parenttype": masters.CONTRACT}, pluck="name", limit_page_length=0)):
		_lock("RA Contract Town", n)
