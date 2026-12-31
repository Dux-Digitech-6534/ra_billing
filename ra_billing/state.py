# Copyright (c) 2026, DUX Digitech. All rights reserved.
"""Data for the page, in the short keys the page draws from (ui/state_example.json of the kit)"""
import frappe
from frappe.utils import flt, today

from ra_billing import bills as B
from ra_billing import engine, masters
from ra_billing.guard import LOCKED_BILL
from ra_billing.permissions import need_project, visible_towns

KIND = {"Pipe laying": "LAY", "Pipe testing": "TEST", "Road restoration": "ROAD", "House connection": "HSC"}
SRC = {"Measurement": "M", "Recovery": "R", "Adjustment": "X", "Imported": "I"}
ROW = {
	"zone": "z", "from_node": "fr", "to_node": "to", "pipe_type": "pt", "length": "len", "cc_length": "cl", "cc_width": "cw", "cc_depth": "cd",
	"soil_width": "sw", "soil_depth": "sd", "soft_length": "rl", "soft_width": "rw", "soft_depth": "rd", "hard_length": "hl", "hard_width": "hw",
	"hard_depth": "hd", "width": "w", "crm_thickness": "t1", "dlc_thickness": "t2", "pqc_thickness": "t3", "paver_new": "pn", "paver_removed": "po",
	"paver_relaid": "pr", "ward": "ward", "connection_no": "no", "mdpe_length": "md", "remark": "rem", "reject_reason": "rj",
}
MEAS = {"zone": "z", "from_node": "fr", "to_node": "to", "mb_no": "mb", "mb_page": "pg", "remark": "rem", "length": "L", "breadth": "B", "height": "H", "reject_reason": "rj"}


def _d(v):
	return str(v)[:10] if v else ""


def _names(users):
	users = [u for u in set(users) if u]
	return dict(frappe.get_all("User", filters={"name": ["in", users]}, fields=["name", "full_name"], as_list=True, limit_page_length=0)) if users else {}


def projects():
	"""Every Site Project the user may see, with its towns, also before anything is billed there"""
	rows, towns = masters.all_rows(), {}
	for t in masters.towns():
		r = rows.get(t.name) or frappe._dict(short_code="")
		towns.setdefault(t.project_name, []).append(frappe._dict(name=t.name, town_name=t.town_name, short_code=r.short_code, contract_value=flt(r.contract_value), rest=masters.parts_total(r)))
	boq = {}
	for i in frappe.get_all("RA BOQ Item", fields=["name", "town", "original_qty", "rate"], limit_page_length=0):
		boq[i.name] = i
	base, item_count = {}, {}
	for i in boq.values():
		base[i.town] = base.get(i.town, 0) + flt(i.original_qty) * flt(i.rate)
		item_count[i.town] = item_count.get(i.town, 0) + 1
	for p in frappe.get_all("RA Provisional Sum", fields=["town", "provision"], limit_page_length=0):
		base[p.town] = base.get(p.town, 0) + flt(p.provision)
	change = {}
	approved = set(frappe.get_all("RA Variation Order", filters={"status": "Approved"}, pluck="name", limit_page_length=0))
	for x in frappe.get_all("RA Variation Item", filters={"parenttype": "RA Variation Order"}, fields=["parent", "boq_item", "amount"], limit_page_length=0):
		if x.parent in approved and x.boq_item in boq:
			t = boq[x.boq_item].town
			change[t] = change.get(t, 0) + flt(x.amount)
	billed = {}
	for b in frappe.get_all("RA Bill", filters={"status": ["in", LOCKED_BILL]}, fields=["town", "works_amount"], limit_page_length=0):
		billed[b.town] = billed.get(b.town, 0) + flt(b.works_amount)
	out, contracts = [], {c.site_project: c for c in frappe.get_all(masters.CONTRACT, fields=["site_project", "package_code", "work_name", "client"], limit_page_length=0)}
	for p in masters.projects():
		c, mine = contracts.get(p) or frappe._dict(), towns.get(p, [])
		out.append({
			"id": p, "title": p, "code": c.package_code or masters.free_package_code(p), "name": c.work_name or "", "client": c.client or "",
			"towns": [{"id": t.name, "name": t.town_name, "c": t.short_code, "n": item_count.get(t.name, 0)} for t in mine],
			"value": engine.r2(sum((t.contract_value or base.get(t.name, 0) + t.rest) + change.get(t.name, 0) for t in mine)),
			"billed": engine.r2(sum(billed.get(t.name, 0) for t in mine)),
		})
	return out


def _project(p):
	return {
		"id": p.site_project, "own": int(not isinstance(p, dict)), "title": p.site_project, "code": p.package_code, "name": p.work_name or "", "client": p.client or "", "contractor": p.contractor or "",
		"loa": p.loa or "", "start": _d(p.start_date), "due": _d(p.original_end), "ext": _d(p.extended_end),
		"set": {
			"over": "block" if p.excess_rule == "Block" else "hold", "provIn": bool(p.include_provisional), "rdt": flt(p.road_deduction),
			"road3": "one" if p.road_sheets == "Combined" else "three", "unt": flt(p.untested_limit),
		},
		"ded": [{"n": d.head, "p": flt(d.percent), "amt": flt(d.fixed_amount), "k": "A" if d.type == "Add" else "D"} for d in p.deductions],
	}


def _rows(towns):
	out = []
	fields = ["name", "town", "entry_type", "entry_date", "dia", "depth_basis", "status", "ra_bill", *ROW]
	for r in frappe.get_all("RA Site Entry", filters={"town": ["in", towns]}, fields=fields, order_by="name", limit_page_length=0):
		k = KIND[r.entry_type]
		o = {"id": r.name, "t": r.town, "k": k, "date": _d(r.entry_date), "dt": r.depth_basis or "Soil only", "status": r.status, "bill": r.ra_bill or "",
			"dia": (r.dia or "") if k == "ROAD" else flt(r.dia)}
		o.update({short: r[f] for f, short in ROW.items() if r[f]})
		out.append(o)
	return out


def _measurements(towns):
	out = []
	fields = ["name", "town", "measurement_date", "boq_item", "stage_idx", "qty", "status", "ra_bill", *MEAS]
	for r in frappe.get_all("RA Measurement", filters={"town": ["in", towns]}, fields=fields, order_by="name", limit_page_length=0):
		o = {"id": r.name, "t": r.town, "l": r.boq_item, "m": r.stage_idx, "date": _d(r.measurement_date), "q": flt(r.qty), "status": r.status, "bill": r.ra_bill or ""}
		o.update({short: r[f] for f, short in MEAS.items() if r[f]})
		out.append(o)
	return out


def _bills(towns):
	bills = B.load_bills({"town": ["in", towns]})
	names = [b.name for b in bills]
	logs = B.children("RA Bill Log", names, ["at", "by_user", "action", "note"], "RA Bill")
	revs = B.children("RA Bill Revision", names, ["revision_no", "at", "by_user", "stage", "works_amount", "net_payable"], "RA Bill")
	who = _names([x.by_user for rows in (*logs.values(), *revs.values()) for x in rows] + [h.manual_by for b in bills for h in b["holds"]])
	out = []
	for b in bills:
		o = {
			"id": b.name, "t": b.town, "no": b.ra_no, "label": b.label or f"RA-{b.ra_no}", "from": _d(b.period_from), "to": _d(b.period_to), "status": b.status,
			"rec": bool(b.recover_excess), "provOut": 0 if b.include_provisional else 1, "op": 1 if b.is_opening else 0, "mine": b.owner == frappe.session.user,
			"lines": [{"l": x.boq_item, "m": x.stage_idx, "q": flt(x.this_qty), "a": flt(x.this_amount), "src": SRC[x.source], "n": x.reason or ""} for x in b["items"]],
			"prov": [{"i": x.provisional_sum, "a": flt(x.amount)} for x in b["provisional"]],
			"ded": [{"n": x["head"], "k": "A" if x["type"] == "Add" else "D", "p": flt(x.percent), "amt": flt(x.fixed_amount)} for x in b["deductions"]],
			"hold": {}, "mh": {}, "un": [],
			"hist": [{"at": _d(x.at), "by": who.get(x.by_user, x.by_user), "act": x.action, "note": x.note or ""} for x in logs[b.name]],
			"revs": [{"no": x.revision_no, "at": _d(x.at), "by": who.get(x.by_user, x.by_user), "stage": x.stage, "net": flt(x.net_payable), "works": flt(x.works_amount)} for x in revs[b.name]],
		}
		for h in b["holds"]:
			k = f"{h.boq_item}|{h.stage_idx}"
			o["hold"][k] = {"h0": flt(h.hold_before), "m": flt(h.measured_qty), "b": flt(h.billed_qty), "h1": flt(h.hold_after), "man": flt(h.manual_qty)}
			if flt(h.manual_qty) > 0:
				o["mh"][k] = {"q": flt(h.manual_qty), "why": h.manual_reason or "", "by": who.get(h.manual_by, h.manual_by or "")}
		if b.status in LOCKED_BILL:
			o["snapVo"] = b.approved_after_vo or 0
			# the figures copied into the bill, so that a later order never changes an old bill
			o["ap"] = {x.boq_item: flt(x.approved_qty) for x in b["items"]}
		else:
			c = B.load_town(b.town)  # one open bill per town
			found = {x["role"] for r in B.entries_of(b.name) for x in engine.derive(r)}
			ap = engine.approved_qty(c["items"], c.vos)
			o["un"] = sorted(r for r in found if engine.link_of(c["items"], ap, c.links, r, c.tpl) is None)
		out.append(o)
	return out


def state(project):
	need_project(project)
	doc = masters.details(project)
	names = visible_towns(project)
	every = names or [""]
	towns, lines, secs = [], [], {}
	for i in frappe.get_all("RA BOQ Item", filters={"town": ["in", every]}, fields=B.ITEM_FIELDS, order_by="town, name", limit_page_length=0):
		o = {"id": i.item_code, "t": i.town, "s": i.section_code or "", "no": i.boq_no or "–", "d": i.item_name, "p": i.description or "", "u": i.uom, "q0": flt(i.original_qty),
			"r": flt(i.rate), "nb": i.is_non_boq or 0, "sl": "" if i.rate_slab in (None, "Base") else i.rate_slab, "b": i.base_item or i.item_code, "m": i.milestone_template}
		if flt(i.royalty_rate):
			o["roy"] = flt(i.royalty_rate)
		if i.stages_assumed:
			o["ta"] = 1
		lines.append(o)
		secs.setdefault(i.town, {})[i.section_code or ""] = i.section or ""
	rows = {x.town: x for x in doc.towns}
	for t in masters.towns(project=project):
		r = rows.get(t.name) or frappe._dict()
		towns.append({"id": t.name, "p": project, "name": t.town_name, "c": r.short_code or "", "dbo": flt(r.contract_value), "links": B.link_dict(t.name), "secs": secs.get(t.name, {}), "src": r.boq_source or "",
			"om": flt(r.om_value), "ast": flt(r.asset_value)})
	codes = {x["id"] for x in lines}
	hidden = frappe.db.count(masters.TOWN, {"project_name": project}) > len(names)
	vos = [{"id": v.name, "p": project, "no": v.vo_no, "title": v.title, "ref": v.reference or "", "date": _d(v.order_date), "status": v.status, "src": v.source_file or "",
		"items": [{"l": x.boq_item, "dq": flt(x.qty_change), "a": flt(x.amount), "w": x.reason or ""} for x in v["items"]]}
		for v in B.load_vos(project, codes if hidden else None)]
	tpl = B.templates()
	return {
		"v": 4, "today": today(), "cp": project, "projects": [_project(doc)], "towns": towns, "lines": lines, "vos": vos,
		"rows": _rows(every), "meas": _measurements(every), "bills": _bills(every),
		"prov": [{"id": p.name, "t": p.town, "no": p.serial_no, "d": p.description, "a": flt(p.provision)}
			for p in frappe.get_all("RA Provisional Sum", filters={"town": ["in", every]}, fields=["name", "town", "serial_no", "description", "provision"], order_by="creation, name", limit_page_length=0)],
		"tp": {n: t["stages"] for n, t in tpl.items()}, "exact": [n for n, t in tpl.items() if t["rate_method"] == "exact"],
		"points": [{"id": x.name, "t": x.title, "p": x.details or "", "done": x.closed}
			for x in frappe.get_all("RA Open Point", filters={"ra_project": project}, fields=["name", "title", "details", "closed"], order_by="creation, name", limit_page_length=0)],
	}
