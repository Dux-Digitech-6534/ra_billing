# Copyright (c) 2026, DUX Digitech. All rights reserved.
"""Every method the page calls. Each one checks login, role, town access and input.

Amounts, rates, previous quantities and totals are never read from the request: engine.py calculates them.
One request is one transaction. An error undoes everything, so nothing here commits."""
import base64
import binascii
import re

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, now_datetime, today

from ra_billing import bills as B
from ra_billing import boq, engine, guard, masters, state
from ra_billing import rows as R
from ra_billing.guard import LOCKED_BILL, OPEN_BILL
from ra_billing.permissions import need, need_admin, need_project, need_town, need_whole_project, visible_towns

SITE_DOCTYPES = ("RA Site Entry", "RA Measurement")


# ---------------------------------------------------------------- input
def _obj(v, kind=dict):
	if isinstance(v, str):
		try:
			v = frappe.parse_json(v)
		except Exception:
			v = None
	if not isinstance(v, kind):
		frappe.throw(_("The request could not be read"))
	return v


def _str(v, limit=140):
	s = "" if v is None or isinstance(v, (dict, list)) else str(v).strip()
	if len(s) > limit:
		frappe.throw(_("Text is too long. The limit is {0} characters").format(limit))
	return s


def _num(v, label):
	n = R.number(v)
	if n is None:
		frappe.throw(_("{0} is not a number").format(_(label)))
	return n


def _date(v, label, needed=False):
	if not v:
		if needed:
			frappe.throw(_("{0} missing").format(_(label)))
		return None
	try:
		return str(getdate(v))
	except Exception:
		frappe.throw(_("{0} is not a valid date").format(_(label)))


def _reason(v, message=None):
	s = _str(v, 500)
	if not s:
		frappe.throw(message or _("Give a reason"))
	return s


def _done(project, **more):
	return {"state": state.state(project), **more}


def _project_of(town):
	return masters.project_of(town)


# ---------------------------------------------------------------- reading
@frappe.whitelist(methods=["GET", "POST"])
def get_projects():
	need()
	return state.projects()


@frappe.whitelist(methods=["GET", "POST"])
def get_state(project: str):
	need()
	return state.state(project)


# ---------------------------------------------------------------- billing details of projects and towns
@frappe.whitelist(methods=["POST"])
def save_project(data: dict | str):
	"""Billing details of a Site Project. name: the Site Project"""
	need("bill")
	data = _obj(data)
	masters.refuse_typed(data, "title", "project_code")
	project = need_whole_project(data.get("name"))
	B.lock_project(project)
	doc = masters.contract(project)
	_details(doc, data)
	guard.save(doc)
	return _done(project)


def _details(doc, data):
	doc.update({f: _str(data.get(f), 500 if f == "work_name" else 140) for f in ("work_name", "client", "contractor", "loa")})
	doc.update({f: _date(data.get(f), label) for f, label in (("start_date", "Commencement"), ("original_end", "Original completion"), ("extended_end", "Extended completion"))})


@frappe.whitelist(methods=["POST"])
def delete_project(project: str):
	"""Removes the BOQ and the billing details of a project that is not in use. The Site Project stays"""
	need("bill")
	need_whole_project(project)
	B.lock_project(project)
	towns = visible_towns(project)
	if any(boq.is_town_used(t) for t in towns) or frappe.db.exists("RA Variation Order", {"ra_project": project}):
		frappe.throw(_("This project has site data, bills or variation orders. It cannot be cleared"))
	for t in towns:
		_clear_town(t)
	for n in frappe.get_all("RA Open Point", filters={"ra_project": project}, pluck="name", limit_page_length=0):
		guard.delete("RA Open Point", n)
	guard.delete(masters.CONTRACT, masters.contract_of(project))
	return _done(project)


def _clear_town(town):
	boq.clear_town(town)
	for n in frappe.get_all("RA Site Upload", filters={"town": town}, pluck="name", limit_page_length=0):
		guard.delete("RA Site Upload", n)


@frappe.whitelist(methods=["POST"])
def save_town(data: dict | str):
	"""Billing details of a town. name: the record of Town At Project"""
	need("bill")
	data = _obj(data)
	masters.refuse_typed(data, "town_name")
	town = need_town(data.get("name"))
	values = {"contract_value": _num(data.get("contract_value"), "Original contract value")}
	values.update({f: engine.r2(_num(data[f], label)) for f, label in (("om_value", "O&M"), ("asset_value", "Asset replacement fund")) if f in data})
	B.lock_town(town)
	code = _str(data.get("town_code"), 5).upper()
	if code and code != masters.code_of(town):
		if any(frappe.db.exists(d, {"town": town}) for d in ("RA BOQ Item", "RA Provisional Sum", "RA Bill", "RA Site Entry", "RA Measurement", "RA Site Upload")):
			frappe.throw(_("The code cannot change after the BOQ is loaded"))
		values["short_code"] = masters.check_code(code, town)
	masters.set_town(town, **values)
	return _done(_project_of(town), town=town)


@frappe.whitelist(methods=["POST"])
def delete_town(town: str):
	"""Removes the BOQ and the billing details of a town that is not in use. The town stays in Town At Project"""
	need("bill")
	need_town(town)
	B.lock_town(town)
	project = _project_of(town)
	if boq.is_town_used(town):
		frappe.throw(_("This town has site data, bills or variation lines. Its BOQ cannot be removed"))
	_clear_town(town)
	doc = masters.contract(project)
	doc.towns = [x for x in doc.towns if x.town != town]
	guard.save(doc)
	return _done(project)


# ---------------------------------------------------------------- BOQ
@frappe.whitelist(methods=["POST"])
def import_boq(town: str, source: str, sections: list | str):
	need("bill")
	need_town(town)
	B.lock_town(town)
	if boq.is_town_used(town):
		frappe.throw(_("This town already has site data, bills or variation lines. Its BOQ cannot be replaced"))
	n, sums = _load_boq(town, source, _obj(sections, list))
	return _done(_project_of(town), items=n, provisional=sums)


def _load_boq(town, source, sections):
	"""Writes the BOQ of a town. The caller has checked access and is_town_used(), and has locked the town."""
	work, prov = boq.clean_sections(sections)
	boq.clear_town(town)
	codes, n, code = {}, 0, masters.code_of(town)
	for title, items in work:
		sec = boq.section_code(codes, title)
		for x in items:
			n += 1
			guard.insert(frappe.get_doc({
				"doctype": "RA BOQ Item", "item_code": f"{code}-{n:03d}", "town": town, "section_code": sec, "section": title, "boq_no": x["no"],
				"item_name": x["name"], "description": x["description"], "uom": x["uom"], "original_qty": x["qty"], "rate": x["rate"], "rate_slab": "Base",
				"milestone_template": boq.guess_template(x["name"], x["description"]), "stages_assumed": 1,
			}))
	for x in prov:
		guard.insert(frappe.get_doc({"doctype": "RA Provisional Sum", "town": town, "serial_no": x["no"], "description": x["name"], "provision": engine.r2(x["qty"] * x["rate"])}))
	masters.set_town(town, boq_source=_str(source, 140))
	return n, len(prov)


TOWN_VALUES = (("contract_value", "Original contract value"), ("om_value", "O&M"), ("asset_value", "Asset replacement fund"))


@frappe.whitelist(methods=["POST"])
def import_project(data: dict | str):
	"""One workbook: the BOQ of several towns of a project. Everything is saved, or nothing.
	data: project, the Site Project. source: name of the file. The details of save_project count only for a project that has
	no contract yet.
	towns: name, the record of Town At Project. town_code when another short code is wanted. Then contract_value, om_value,
	asset_value, sections as in import_boq, and replace = 1 when the town already has a BOQ. A typed name is refused."""
	need("bill")
	data = _obj(data)
	given = [_obj(t) for t in _obj(data.get("towns") or [], list)]
	if not given:
		frappe.throw(_("Choose at least one town"))
	if len(given) > 30:
		frappe.throw(_("Import up to {0} towns at a time").format(30))
	masters.refuse_typed(data, "title", "project_code")
	project, source = need_project(data.get("project")), _str(data.get("source"), 500)[:140]
	for t in given:
		masters.refuse_typed(t, "town_name")
		need_town(t.get("name"))
		if _project_of(t["name"]) != project:
			frappe.throw(_("{0} is a town of {1}, not of {2}").format(masters.town_name(t["name"]), _project_of(t["name"]), project))
	names = [t["name"] for t in given]
	if len(set(names)) != len(names):
		frappe.throw(_("The same town is chosen twice"))
	first = not masters.contract_of(project)
	B.lock_project(project)
	if first:
		doc = masters.contract(project)
		_details(doc, data)
		guard.save(doc)
	for t in sorted(given, key=lambda t: t["name"]):
		masters.ensure_town(t["name"], _str(t.get("town_code"), 5))
		B.lock_town(t["name"])
	out = []
	for t in given:
		town, title = t["name"], masters.town_name(t["name"])
		if boq.is_town_used(town):
			frappe.throw(_("{0} already has site data, bills or variation lines. Its BOQ cannot be replaced").format(title))
		if frappe.db.exists("RA BOQ Item", {"town": town}) and not cint(t.get("replace")):
			frappe.throw(_("{0} already has a BOQ. Refresh the page and try again").format(title))
		# what a person has typed stays
		row = masters.row_of(town)
		values = {f: engine.r2(_num(t.get(f), label)) for f, label in TOWN_VALUES}
		masters.set_town(town, **{f: v for f, v in values.items() if v and not flt(row.get(f))})
		n, sums = _load_boq(town, source, _obj(t.get("sections"), list))
		out.append({"town": town, "items": n, "provisional": sums})
	return _done(project, towns=out)


@frappe.whitelist(methods=["POST"])
def save_boq_item(data: dict | str):
	need("bill")
	data = _obj(data)
	if data.get("name"):
		return _edit_item(data)
	need_admin(_("Only an RA admin can add a BOQ item"))
	town = need_town(data.get("town"))
	B.lock_town(town)
	template = _str(data.get("milestone_template")) or "Full"
	if not frappe.db.exists("RA Milestone Template", template):
		frappe.throw(_("Unknown payment stages: {0}").format(template))
	secs = boq.sections_of(town)
	title = _str(data.get("section")) or "General"
	values = {
		"boq_no": _str(data.get("boq_no")) or "–", "item_name": _str(data.get("item_name"), 200), "uom": _str(data.get("uom")) or "Nos",
		"original_qty": _num(data.get("original_qty"), "Quantity"), "rate": _num(data.get("rate"), "Rate"), "milestone_template": template,
		"section": title, "section_code": boq.section_code(secs, title),
	}
	if values["original_qty"] <= 0:
		frappe.throw(_("Enter a quantity above zero"))
	doc = guard.insert(frappe.get_doc({"doctype": "RA BOQ Item", "item_code": boq.next_code(town), "town": town, "rate_slab": "Base", **values}))
	return _done(_project_of(town), item=doc.name)


def _parts(town):
	"""The four parts of the contract value: work items, provisional sums, O&M, asset replacement fund"""
	work = sum(flt(i.original_qty) * flt(i.rate) for i in frappe.get_all("RA BOQ Item", filters={"town": town}, fields=["original_qty", "rate"], limit_page_length=0))
	sums = sum(flt(p) for p in frappe.get_all("RA Provisional Sum", filters={"town": town}, pluck="provision", limit_page_length=0))
	return work + sums + masters.parts_total(masters.row_of(town))


def _follow_value(town, before):
	"""The contract value was the sum of its parts, so it stays the sum. Another value, typed by a person, is left alone"""
	value = flt(masters.row_of(town).contract_value)
	if value and abs(value - before) <= 1:
		masters.set_town(town, contract_value=engine.r2(value + _parts(town) - before))


def _recalculate(town, item, said):
	"""The open bill of the town, after a change of a BOQ item. Its history tells what changed"""
	name = B.open_bill(town)
	if not name:
		return
	bill = frappe.get_doc("RA Bill", name)
	inside = any(x.boq_item == item for x in [*bill.items, *bill.holds])
	B.add_revision(bill, "Before a change")
	B.rebuild(bill)
	B.add_revision(bill, "BOQ change")
	if inside or any(x.boq_item == item for x in bill.items):
		B.log(bill, _("BOQ item {0} changed").format(item), ", ".join(said))
	guard.save(bill)


def _edit_item(data):
	"""Only the fields that are sent change. Amounts are never taken from the page"""
	town = frappe.db.get_value("RA BOQ Item", data["name"], "town") if isinstance(data["name"], str) else None
	if not town:
		frappe.throw(_("BOQ item not found"), frappe.DoesNotExistError)
	project = _project_of(need_town(town))
	B.lock_project(project)
	doc, before, said = frappe.get_doc("RA BOQ Item", data["name"]), _parts(town), []
	for f, limit in (("boq_no", 140), ("item_name", 200), ("description", 2000), ("uom", 140)):
		if f in data:
			doc.set(f, _str(data[f], limit) or {"boq_no": "–", "uom": "Nos"}.get(f, ""))
	title = _str(data.get("section"))
	if title and title != doc.section:
		doc.section, doc.section_code = title, boq.section_code(boq.sections_of(town), title)
	template = _str(data.get("milestone_template"))
	if template and template != doc.milestone_template:
		if not frappe.db.exists("RA Milestone Template", template):
			frappe.throw(_("Unknown payment stages: {0}").format(template))
		doc.milestone_template = template
	orders = [frappe.get_doc("RA Variation Order", n) for n in sorted({x.parent for x in frappe.get_all("RA Variation Item", filters={"boq_item": doc.name}, fields=["parent"], limit_page_length=0)})]
	old_qty, old_rate = flt(doc.original_qty), flt(doc.rate)
	if "original_qty" in data and abs(_num(data["original_qty"], "Quantity") - old_qty) > 1e-9:
		qty = _num(data["original_qty"], "Quantity")
		if doc.is_non_boq or doc.base_item:
			frappe.throw(_("{0} comes from a variation order. Its quantity is changed there").format(doc.name))
		if frappe.db.exists("RA BOQ Item", {"base_item": doc.name}):
			frappe.throw(_("{0} has a second rate for the quantity beyond 10%. Its BOQ quantity cannot change. Use a variation order").format(doc.name))
		if qty <= 0:
			frappe.throw(_("Enter a quantity above zero"))
		less = sum(flt(x.qty_change) for o in orders if o.status == "Approved" for x in o.items if x.boq_item == doc.name)
		if engine.r4(qty + less) < 0:
			frappe.throw(_("Approved orders take out {0} {1}. The BOQ quantity cannot be below that").format(f"{-less:g}", doc.uom))
		doc.original_qty = qty
		said.append(_("quantity {0} to {1}").format(f"{old_qty:.12g}", f"{qty:.12g}"))
	if "rate" in data and abs(_num(data["rate"], "Rate") - old_rate) > 1e-9:
		doc.rate = _num(data["rate"], "Rate")
		said.append(_("rate {0} to {1}").format(f"{old_rate:.12g}", f"{flt(doc.rate):.12g}"))
	_save_family(doc)
	if said:
		if flt(doc.rate) != old_rate:
			for o in orders:
				for x in o.items:
					if x.boq_item == doc.name:
						x.amount = engine.r2(flt(x.qty_change) * flt(doc.rate))
				guard.save(o)
		_follow_value(town, before)
		_recalculate(town, doc.name, said)
	return _done(project, item=doc.name)


@frappe.whitelist(methods=["POST"])
def save_provisional_sum(data: dict | str):
	need("bill")
	data = _obj(data)
	name = data.get("name")
	if not name:
		need_admin(_("Only an RA admin can add a provisional sum"))
	town = need_town(frappe.db.get_value("RA Provisional Sum", name, "town") if name else data.get("town"))
	B.lock_town(town)
	before = _parts(town)
	values = {"description": _str(data.get("description"), 500), "provision": engine.r2(_num(data.get("provision"), "Provision amount"))}
	if not values["description"]:
		frappe.throw(_("Enter the description"))
	if name:
		doc = frappe.get_doc("RA Provisional Sum", name)
		doc.update(values)
		guard.save(doc)
	else:
		no = _str(data.get("serial_no"), 40)
		if not no:
			n = 1
			while frappe.db.exists("RA Provisional Sum", {"town": town, "serial_no": str(n)}):
				n += 1
			no = str(n)
		if frappe.db.exists("RA Provisional Sum", {"town": town, "serial_no": no}):
			frappe.throw(_("Provisional sum number {0} is already there").format(no))
		doc = guard.insert(frappe.get_doc({"doctype": "RA Provisional Sum", "town": town, "serial_no": no, **values}))
	_follow_value(town, before)
	return _done(_project_of(town), item=doc.name)


def _item(name):
	town = frappe.db.get_value("RA BOQ Item", name, "town") if isinstance(name, str) else None
	if not town:
		frappe.throw(_("BOQ item not found"), frappe.DoesNotExistError)
	need_town(town)
	B.lock_town(town)
	return frappe.get_doc("RA BOQ Item", name)


def _save_family(doc):
	"""Rate slabs of an item use the same stages and royalty"""
	guard.save(doc)
	for n in frappe.get_all("RA BOQ Item", filters={"base_item": doc.name}, pluck="name", limit_page_length=0):
		slab = frappe.get_doc("RA BOQ Item", n)
		slab.milestone_template, slab.stages_assumed = doc.milestone_template, doc.stages_assumed
		guard.save(slab)


@frappe.whitelist(methods=["POST"])
def set_item_stages(item: str, template: str):
	need("bill")
	doc = _item(item)
	if not frappe.db.exists("RA Milestone Template", template):
		frappe.throw(_("Unknown payment stages: {0}").format(template))
	if doc.base_item:
		frappe.throw(_("Change the stages on the base item {0}").format(doc.base_item))
	doc.milestone_template, doc.stages_assumed = template, 0
	_save_family(doc)
	return _done(_project_of(doc.town))


@frappe.whitelist(methods=["POST"])
def set_item_royalty(item: str, royalty: float | str):
	need("bill")
	doc = _item(item)
	was, doc.royalty_rate = flt(doc.royalty_rate), _num(royalty, "Royalty")
	guard.save(doc)
	_recalculate(doc.town, doc.name, [_("royalty {0} to {1}").format(f"{was:g}", f"{flt(doc.royalty_rate):g}")])
	return _done(_project_of(doc.town))


# ---------------------------------------------------------------- site data
def _mark(doc, checked):
	doc.status = "Verified" if checked else "Submitted"
	doc.verified_by = frappe.session.user if checked else None
	doc.verified_on = now_datetime() if checked else None
	doc.reject_reason = None


def _upload(town, info):
	info = info if isinstance(info, dict) else {}
	name = info.get("name")
	if name:
		doc = frappe.get_doc("RA Site Upload", _str(name))
		if doc.town != town:
			frappe.throw(_("This photo belongs to another town"))
		return doc
	kind = info.get("upload_type") or "Excel or CSV"
	if kind not in ("Excel or CSV", "Pasted rows"):
		frappe.throw(_("Unknown type of upload"))
	return guard.insert(frappe.get_doc({"doctype": "RA Site Upload", "town": town, "upload_type": kind, "file_name": _str(info.get("file_name"))[:140],
		"rows_with_errors": max(0, cint(info.get("rows_with_errors")))}))


@frappe.whitelist(methods=["POST"])
def save_site_rows(town: str, rows: list | str, checked: int = 0, upload: dict | str | None = None):
	"""All rows are saved, or none. Rows already saved are skipped."""
	need("site", "bill")
	if checked:
		need("bill", "pmc")
	need_town(town)
	B.lock_town(town)
	given = _obj(rows, list)
	if not given:
		frappe.throw(_("There are no rows to save"))
	if len(given) > R.MAX_ROWS:
		frappe.throw(_("Send up to {0} rows at a time").format(R.MAX_ROWS))
	items = dict(frappe.get_all("RA BOQ Item", filters={"town": town}, fields=["name", "milestone_template"], as_list=True, limit_page_length=0))
	stages = {n: [s[0] for s in t["stages"]] for n, t in B.templates().items()}
	seen = R.saved_keys(town)
	ready, errors, warnings, skipped = [], [], [], 0
	for n, r in enumerate(given, 1):
		if not isinstance(r, dict):
			frappe.throw(_("The rows could not be read"))
		at = R.text(r.get("source_row"), "Row", [])[:140] or _("Row {0}").format(n)
		if r.get("entry_type") == "Other item":
			values, bad = R.clean_measurement(r, town, items, stages)
			warn, doctype = [], "RA Measurement"
		else:
			values, bad, warn = R.clean_entry(r)
			doctype = "RA Site Entry"
		if bad:
			errors.append(f"{at}: " + ". ".join(bad))
			continue
		key = R.duplicate_key(values)
		if seen.get(key) and not cint(r.get("allow_duplicate")):
			seen[key] -= 1
			skipped += 1
			continue
		warnings += [f"{at}: {w}" for w in warn]
		ready.append((doctype, values, at))
	if errors:
		guard.stop(errors[:100], _("No row was saved"))
	if not ready:
		return _done(_project_of(town), saved=0, skipped=skipped, warnings=[])
	file = _upload(town, _obj(upload) if upload else {})
	for doctype, values, at in ready:
		doc = frappe.get_doc({"doctype": doctype, "town": town, **values, "upload": file.name})
		if doctype == "RA Site Entry":
			doc.source_row = at
		_mark(doc, checked)
		guard.insert(doc)
	file.rows_saved, file.rows_skipped = cint(file.rows_saved) + len(ready), cint(file.rows_skipped) + skipped
	guard.save(file)
	warnings += _not_linked(town, [v for d, v, _at in ready if d == "RA Site Entry"])
	return _done(_project_of(town), saved=len(ready), skipped=skipped, upload=file.name, warnings=warnings[:100])


def _not_linked(town, entries):
	c = B.load_town(town)
	ap = engine.approved_qty(c["items"], c.vos)
	roles = {x["role"] for r in entries for x in engine.derive(r)}
	return [_("No BOQ item linked for {0}").format(R.role_name(r)) for r in sorted(roles) if engine.link_of(c["items"], ap, c.links, r, c.tpl) is None]


def _save_row(doctype, data, checked, reason, clean):
	"""One site row. A row in an open bill needs a reason, goes into the history of the bill, and the bill is rebuilt."""
	need("site", "bill", "pmc", "piu")
	data = _obj(data)
	name = data.get("name")
	town = need_town(frappe.db.get_value(doctype, _str(name), "town") if name else data.get("town"))
	B.lock_town(town)
	doc = frappe.get_doc(doctype, name) if name else None
	if doc and doc.status == "Billed":
		frappe.throw(_("{0} is in an approved bill and cannot change").format(name))
	if doc and doc.ra_bill:
		need("bill", "pmc", "piu")
		reason = _reason(reason, _("Give the reason for the change"))
	else:
		need("site", "bill")
		if checked:
			need("bill", "pmc")
		if doc and doc.status == "Verified":
			frappe.throw(_("{0} is already checked. Undo the check first").format(name))
	if doc:
		data["entry_type"] = doc.get("entry_type")
	values, errors, warnings = clean(data, town)
	if errors:
		guard.stop(errors, _("Not saved"))
	if not doc:
		doc = frappe.get_doc({"doctype": doctype, "town": town, **values})
		if data.get("upload"):
			file = _upload(town, {"name": data["upload"]})
			doc.upload = file.name
			file.rows_saved = cint(file.rows_saved) + 1
			guard.save(file)
		_mark(doc, checked)
		guard.insert(doc)
	else:
		said = R.changes(doc.get("entry_type"), doc, values)
		doc.update(values)
		if not doc.ra_bill:
			_mark(doc, checked)
		guard.save(doc)
		if doc.ra_bill and said:
			bill = frappe.get_doc("RA Bill", doc.ra_bill)
			B.add_revision(bill, "Before a change")
			B.rebuild(bill)
			B.add_revision(bill, "Correction")
			B.log(bill, _("Corrected {0}").format(name), ", ".join(said) + ". " + _("Reason: {0}").format(reason))
			guard.save(bill)
	if doctype == "RA Site Entry":
		warnings = [*warnings, *_not_linked(town, [doc.as_dict()])]
	return _done(_project_of(town), name=doc.name, warnings=warnings)


@frappe.whitelist(methods=["POST"])
def save_site_entry(data: dict | str, checked: int = 0, reason: str | None = None):
	return _save_row("RA Site Entry", data, checked, reason, lambda d, t: R.clean_entry(d))


@frappe.whitelist(methods=["POST"])
def save_measurement(data: dict | str, checked: int = 0, reason: str | None = None):
	return _save_row("RA Measurement", data, checked, reason, lambda d, t: (*R.clean_measurement(d, t), []))


@frappe.whitelist(methods=["POST"])
def set_site_rows(names: list | str, action: str, reason: str | None = None):
	steps = {
		"check": (("bill", "pmc"), "Submitted", "Verified"), "uncheck": (("bill", "pmc"), "Verified", "Submitted"),
		"reject": (("bill", "pmc"), "Submitted", "Rejected"), "submit": (("site", "bill"), "Rejected", "Submitted"),
	}
	if action not in steps:
		frappe.throw(_("Unknown action"))
	who, before, after = steps[action]
	need(*who)
	names = list(dict.fromkeys(_str(n) for n in _obj(names, list)))
	if not names or len(names) > 5000:
		frappe.throw(_("Choose the rows first"))
	if action == "reject":
		reason = _reason(reason)
	found = {}
	for d in SITE_DOCTYPES:
		for r in frappe.get_all(d, filters={"name": ["in", names]}, fields=["name", "town", "status", "ra_bill"], limit_page_length=0):
			found[r.name] = (d, r)
	if len(found) != len(names):
		frappe.throw(_("Some rows were not found. Refresh the page"))
	towns = sorted({r.town for _d, r in found.values()})
	for t in towns:
		need_town(t)
		B.lock_town(t)
	bad = [n for n, (_d, r) in found.items() if r.status != before or r.ra_bill]
	if bad:
		frappe.throw(_("{0} is not in the status {1} or is already in a bill").format(", ".join(sorted(bad)[:5]), before))
	for n in names:
		doc = frappe.get_doc(found[n][0], n)
		_mark(doc, action == "check")
		doc.status = after
		if action == "reject":
			doc.reject_reason = reason
		guard.save(doc)
	projects = {_project_of(t) for t in towns}
	return _done(projects.pop(), count=len(names))


@frappe.whitelist(methods=["POST"])
def attach_slip(town: str, file_name: str, file: str):
	need("site", "bill")
	need_town(town)
	m = re.fullmatch(r"data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/=\s]+)", file or "")
	if not m:
		frappe.throw(_("Send a photo: JPG, PNG or WEBP"))
	try:
		content = base64.b64decode(m[2], validate=False)
	except (binascii.Error, ValueError):
		frappe.throw(_("The photo could not be read"))
	if len(content) > 8 * 1024 * 1024:
		frappe.throw(_("The photo is larger than 8 MB"))
	magic = {"jpeg": content[:3] == b"\xff\xd8\xff", "png": content[:8] == b"\x89PNG\r\n\x1a\n", "webp": content[:4] == b"RIFF" and content[8:12] == b"WEBP"}
	if not magic[m[1]]:
		frappe.throw(_("The file is not a photo"))
	stem = re.sub(r"[^A-Za-z0-9 _-]", "", _str(file_name, 200).rsplit(".", 1)[0]).strip()[:80] or "slip"
	doc = guard.insert(frappe.get_doc({"doctype": "RA Site Upload", "town": town, "upload_type": "Photo of site slip", "file_name": stem}))
	saved = frappe.get_doc({"doctype": "File", "file_name": f"{doc.name}-{stem}.{'jpg' if m[1] == 'jpeg' else m[1]}", "is_private": 1, "content": content,
		"attached_to_doctype": "RA Site Upload", "attached_to_name": doc.name, "attached_to_field": "file"})
	saved.insert(ignore_permissions=True)
	doc.file = saved.file_url
	guard.save(doc)
	return {"upload": doc.name, "url": saved.file_url}


@frappe.whitelist(methods=["POST"])
def save_links(town: str, links: dict | str):
	"""links: every choice of the town, {link key: item code, or "-" for do not bill}"""
	need("bill")
	need_town(town)
	B.lock_town(town)
	links = _obj(links)
	c = B.load_town(town)
	ap = engine.approved_qty(c["items"], c.vos)
	doc = masters.contract(_project_of(town))
	doc.links = [x for x in doc.links if x.town != town]
	for key, item in links.items():
		key = _str(key)
		if key not in engine.ROLES and not B.LINK_KEY.fullmatch(key):
			frappe.throw(_("Unknown linked quantity: {0}").format(key))
		item = _str(item)
		# only choices that differ from the automatic one are kept
		if item and item != engine.auto_link(c["items"], ap, key):
			doc.append("links", {"town": town, "link_key": key, "boq_item": None if item == "-" else item, "do_not_bill": int(item == "-")})
	guard.save(doc)  # RAContract.on_update rebuilds the open bill
	return _done(doc.site_project)


# ---------------------------------------------------------------- bills
def _bill(name, *states):
	town = frappe.db.get_value("RA Bill", name, "town") if isinstance(name, str) else None
	if not town:
		frappe.throw(_("Bill not found"), frappe.DoesNotExistError)
	need_town(town)
	B.lock_town(town)
	doc = frappe.get_doc("RA Bill", name)
	if states and doc.status not in states:
		frappe.throw(_("{0} is {1}. This step is not possible now").format(doc.name, _(doc.status)))
	return doc


def _saved(doc, **more):
	guard.save(doc)
	return _done(_project_of(doc.town), bill=doc.name, **more)


def _free_rows(town, period_to):
	return [(d, frappe.get_all(d, filters={"town": town, "status": "Verified", "ra_bill": ["is", "not set"], f: ["<=", period_to]}, pluck="name", limit_page_length=0))
		for d, f in (("RA Site Entry", "entry_date"), ("RA Measurement", "measurement_date"))]


def _attach_rows(doc):
	n = 0
	for d, names in _free_rows(doc.town, doc.period_to):
		if names:
			frappe.db.set_value(d, {"name": ["in", names]}, "ra_bill", doc.name)
			n += len(names)
	return n


@frappe.whitelist(methods=["POST"])
def create_bill(town: str, period_from: str, period_to: str, include_site_data: int = 1, recover_excess: int = 1, ra_no: int | None = None):
	"""ra_no is used only for the first bill of a town"""
	need("bill")
	need_town(town)
	B.lock_town(town)
	is_open = B.open_bill(town)
	if is_open:
		frappe.throw(_("{0} is still a draft. Mark it as paid or delete it before starting the next bill").format(is_open))
	if not frappe.db.exists("RA BOQ Item", {"town": town}):
		frappe.throw(_("Import the BOQ of this town first"))
	start, end = _date(period_from, "Measured from", True), _date(period_to, "Measured up to", True)
	if start > end:
		frappe.throw(_("Check the measurement period"))
	last = frappe.get_all("RA Bill", filters={"town": town}, fields=["name", "ra_no"], order_by="ra_no desc", limit_page_length=1)
	no = last[0].ra_no + 1 if last else cint(ra_no) or 1
	if not 1 <= no <= 999:
		frappe.throw(_("Enter the RA bill number"))
	project = masters.details(_project_of(town))
	doc = frappe.get_doc({
		"doctype": "RA Bill", "town": town, "ra_no": no, "label": f"RA-{no}", "period_from": start, "period_to": end, "status": "Draft",
		"recover_excess": int(bool(recover_excess)), "include_provisional": project.include_provisional,
		"deductions": [{"head": d.head, "type": d.type, "percent": d.percent, "fixed_amount": d.fixed_amount} for d in project.deductions],
	})
	if last:
		# holds made by a person stay until a person sets them to 0
		for h in frappe.get_doc("RA Bill", last[0].name).holds:
			if flt(h.manual_qty) > 0:
				doc.append("holds", {"boq_item": h.boq_item, "stage_idx": h.stage_idx, "manual_qty": h.manual_qty, "manual_reason": h.manual_reason, "manual_by": h.manual_by})
	guard.insert(doc)
	count = _attach_rows(doc) if include_site_data else 0
	B.rebuild(doc)
	B.log(doc, _("Draft created"))
	return _saved(doc, rows=count)


@frappe.whitelist(methods=["POST"])
def save_opening(town: str, ra_no: int, period_to: str, rows: list | str, provisional: list | str | None = None, sheet_total: float | str | None = None):
	"""What was billed up to the last bill made outside the app. It becomes a locked bill, so the next bill of the town
	starts from it. rows: boq_item, stage_idx, qty billed so far, hold. Amounts are calculated from the BOQ rates.
	sheet_total is only written into the history, for comparison."""
	need("bill")
	need_town(town)
	B.lock_town(town)
	if frappe.db.exists("RA Bill", {"town": town}):
		frappe.throw(_("This town already has a bill. An opening balance is possible only before the first bill"))
	c = B.load_town(town)
	if not c["items"]:
		frappe.throw(_("Import the BOQ of this town first"))
	if not 1 <= ra_no <= 998:
		frappe.throw(_("Enter the number of the last RA bill"))
	end = _date(period_to, "Measured up to", True)
	if getdate(end) > getdate(today()):
		frappe.throw(_("The date cannot be in the future"))
	errors, items, holds, seen = [], [], [], set()
	for n, x in enumerate(_obj(rows, list), 1):
		x = _obj(x)
		item, qty, hold = c.by.get(x.get("boq_item")), R.number(x.get("qty")), R.number(x.get("hold"))
		at = _("Row {0}").format(n) + (f", {item.item_code}" if item else "")
		if not item:
			errors.append(_("{0}: BOQ item not found").format(at))
			continue
		stages = c.tpl[item.milestone_template]["stages"]
		st = cint(x.get("stage_idx")) if x.get("stage_idx") not in (None, "") else -1
		if not 0 <= st < len(stages):
			errors.append(_("{0}: payment stage not found").format(at))
			continue
		if (item.item_code, st) in seen:
			errors.append(_("{0}: the same item and stage is there twice").format(at))
			continue
		seen.add((item.item_code, st))
		if qty is None or hold is None or qty < 0 or hold < 0:
			errors.append(_("{0}: quantity and hold must be numbers, zero or more").format(at))
			continue
		if hold and item.base_item:
			errors.append(_("{0}: write the hold on the base item {1}").format(at, item.base_item))
			continue
		name = stages[st][0]
		if qty:
			items.append(dict(boq_item=item.item_code, stage_idx=st, stage_name=name, this_qty=qty, this_amount=engine.line_amount(item, st, qty, c.tpl), source="Imported"))
		if hold:
			holds.append(dict(boq_item=item.item_code, stage_idx=st, stage_name=name, hold_before=hold, measured_qty=0, billed_qty=0, hold_after=hold,
				hold_amount=engine.hold_value(c["items"], item.item_code, st, hold, c.tpl)))
	known = set(frappe.get_all("RA Provisional Sum", filters={"town": town}, pluck="name", limit_page_length=0))
	claims = {}
	for x in _obj(provisional or [], list):
		x = _obj(x)
		name, amount = x.get("provisional_sum"), R.number(x.get("amount"))
		if name not in known or name in claims:
			errors.append(_("Provisional sum not found: {0}").format(str(name)[:40]))
		elif amount is None or amount < 0:
			errors.append(_("{0}: the claim must be a number, zero or more").format(name))
		else:
			claims[name] = engine.r2(amount)
	if errors:
		guard.stop(errors[:100], _("Not saved"))
	if not items:
		frappe.throw(_("Enter the billed quantity of at least one item"))
	doc = frappe.get_doc({
		"doctype": "RA Bill", "town": town, "ra_no": ra_no, "label": _("Up to RA-{0} (opening)").format(ra_no), "is_opening": 1, "period_to": end, "status": "Imported",
		"approved_after_vo": max((v.vo_no for v in c.vos if v.status == "Approved"), default=0), "include_provisional": 0, "items": items, "holds": holds,
		"provisional": [dict(provisional_sum=n, amount=a) for n, a in claims.items() if a],
	})
	B.set_figures(doc, c)
	B.set_money(doc)
	total = R.number(sheet_total) if sheet_total not in (None, "") else None
	note = _("Works {0} from {1} lines, {2} holds").format(f"{doc.works_amount:.2f}", len(items), len(holds))
	if total is not None:
		note += ". " + _("Total in the sheet {0}, difference {1}").format(f"{total:.2f}", f"{total - doc.works_amount:.2f}")
	B.log(doc, _("Opening balance entered, up to RA-{0}").format(ra_no), note)
	guard.insert(doc)
	return _done(_project_of(town), bill=doc.name)


@frappe.whitelist(methods=["POST"])
def delete_opening(bill: str):
	"""Only while it is the only bill of the town, so that no later bill loses its starting point"""
	need("bill")
	doc = _bill(bill, "Imported")
	if not doc.is_opening or frappe.db.count("RA Bill", {"town": doc.town}) > 1:
		frappe.throw(_("This opening balance is already used by a later bill"))
	project = _project_of(doc.town)
	frappe.flags.ra_opening = doc.name
	try:
		guard.delete("RA Bill", doc.name)
	finally:
		frappe.flags.ra_opening = None
	return _done(project)


@frappe.whitelist(methods=["POST"])
def pull_site_data(bill: str):
	need("bill")
	doc = _bill(bill, "Draft")
	count = _attach_rows(doc)
	B.rebuild(doc)
	return _saved(doc, rows=count)


@frappe.whitelist(methods=["POST"])
def remove_site_row(bill: str, name: str):
	need("bill")
	doc = _bill(bill, "Draft")
	for d in SITE_DOCTYPES:
		if frappe.db.get_value(d, _str(name), "ra_bill") == doc.name:
			frappe.db.set_value(d, name, "ra_bill", None)
			B.rebuild(doc)
			B.log(doc, _("Removed {0} from the bill").format(name))
			return _saved(doc)
	frappe.throw(_("{0} is not in this bill").format(name))


@frappe.whitelist(methods=["POST"])
def set_recovery(bill: str, on: int):
	need("bill")
	doc = _bill(bill, "Draft")
	doc.recover_excess = int(bool(on))
	B.rebuild(doc)
	B.log(doc, _("Recovery of earlier excess turned on") if on else _("Recovery of earlier excess turned off"))
	return _saved(doc)


def _stage(doc, item, stage_idx):
	found = frappe.db.get_value("RA BOQ Item", item, ["town", "milestone_template", "item_name", "uom"], as_dict=True) if isinstance(item, str) else None
	if not found or found.town != doc.town:
		frappe.throw(_("BOQ item not found"))
	if not 0 <= stage_idx < frappe.db.count("RA Milestone Stage", {"parent": found.milestone_template, "parenttype": "RA Milestone Template"}):
		frappe.throw(_("Payment stage not found"))
	return found


@frappe.whitelist(methods=["POST"])
def set_hold(bill: str, item: str, stage_idx: int, qty: float | str, reason: str | None = None):
	need("bill", "pmc", "piu")
	doc = _bill(bill, *OPEN_BILL)
	found = _stage(doc, item, stage_idx)
	qty, reason = _num(qty, "Quantity"), _reason(reason)
	row = next((h for h in doc.holds if h.boq_item == item and h.stage_idx == stage_idx), None)
	most = engine.r4(flt(row.measured_qty) + flt(row.hold_before)) if row else 0
	if qty < 0 or qty > most + 1e-6:
		frappe.throw(_("The hold must be between 0 and the measured quantity, {0} {1}").format(f"{most:g}", found.uom))
	manual = [m for m in B.as_engine(doc)["manual_holds"] if (m["boq_item"], m["stage_idx"]) != (item, stage_idx)]
	if qty:
		manual.append(dict(boq_item=item, stage_idx=stage_idx, qty=qty, reason=reason, by=frappe.session.user))
	B.add_revision(doc, "Before a change")
	B.rebuild(doc, manual)
	B.add_revision(doc, "Hold")
	B.log(doc, _("Hold on {0}: {1} {2}").format(found.item_name[:90], f"{qty:g}", found.uom), reason)
	return _saved(doc)


@frappe.whitelist(methods=["POST"])
def save_adjustment(bill: str, item: str, stage_idx: int, qty: float | str, reason: str | None = None):
	need("bill")
	doc = _bill(bill, "Draft")
	_stage(doc, item, stage_idx)
	qty, reason = _num(qty, "Quantity"), _reason(reason, _("Every adjustment line needs a reason"))
	B.add_revision(doc, "Before a change")
	keep = [x for x in doc.items if not (x.source == "Adjustment" and x.boq_item == item and x.stage_idx == stage_idx)]
	was = len(doc.items) != len(keep)
	if not qty and not was:
		frappe.throw(_("Enter a quantity"))
	doc.set("items", keep)
	if qty:
		doc.append("items", dict(boq_item=item, stage_idx=stage_idx, this_qty=qty, this_amount=0, source="Adjustment", reason=reason))
	B.rebuild(doc)
	B.add_revision(doc, "Adjustment")
	B.log(doc, _("Adjustment on {0}: {1}").format(item, f"{qty:g}"), reason)
	return _saved(doc)


@frappe.whitelist(methods=["POST"])
def save_bill_provisional(bill: str, rows: list | str):
	need("bill")
	doc = _bill(bill, "Draft")
	given = _obj(rows, list)
	known = set(frappe.get_all("RA Provisional Sum", filters={"town": doc.town}, pluck="name", limit_page_length=0))
	files = {x.provisional_sum: x.attachment for x in doc.provisional}
	doc.set("provisional", [])
	seen = set()
	for x in given:
		x = _obj(x)
		n, a = x.get("provisional_sum"), engine.r2(_num(x.get("amount"), "Claim"))
		if n not in known or n in seen:
			frappe.throw(_("Provisional sum not found"))
		if a < 0:
			frappe.throw(_("The claim cannot be below zero"))
		seen.add(n)
		if a:
			doc.append("provisional", dict(provisional_sum=n, amount=a, attachment=files.get(n)))
	B.rebuild(doc)
	return _saved(doc)


def _deductions(given):
	out = []
	for x in given:
		x = _obj(x)
		head, p, a = _str(x.get("head")), _num(x.get("percent"), "Percent"), engine.r2(_num(x.get("fixed_amount"), "Fixed amount"))
		if not head:
			frappe.throw(_("Enter the name of the deduction"))
		if x.get("type") not in ("Deduct", "Add") or not 0 <= p <= 100 or a < 0:
			frappe.throw(_("Check the rate and amount of {0}").format(head))
		out.append(dict(head=head, type=x["type"], percent=p, fixed_amount=a))
	return out


@frappe.whitelist(methods=["POST"])
def save_bill_deductions(bill: str, rows: list | str):
	need("bill")
	doc = _bill(bill, "Draft")
	doc.set("deductions", _deductions(_obj(rows, list)))
	B.rebuild(doc)
	return _saved(doc)


@frappe.whitelist(methods=["POST"])
def set_bill(name: str, action: str, note: str | None = None):
	"""A bill is a draft until it is paid. final: locks it as Paid. draft: takes a bill of the earlier, longer flow back. delete: draft only"""
	steps = {"final": OPEN_BILL, "draft": ("Submitted", "PMC Verified"), "delete": ("Draft",)}
	if action not in steps:
		frappe.throw(_("Unknown action"))
	need("bill")
	doc = _bill(name, *steps[action])
	if action == "delete":
		project = _project_of(doc.town)
		for d in SITE_DOCTYPES:
			frappe.db.set_value(d, {"ra_bill": doc.name}, "ra_bill", None)
		guard.delete("RA Bill", doc.name)
		return _done(project)
	if action == "draft":
		B.rebuild(doc)
		doc.status = "Draft"
		B.log(doc, _("Back to draft"), _str(note, 500))
		return _saved(doc)
	c = B.load_town(doc.town)
	B.stop_on_errors(doc, c)
	doc.approved_after_vo = max((v.vo_no for v in c.vos if v.status == "Approved"), default=0)
	doc.payment_reference = _str(note, 500)
	doc.status = "Paid"
	B.add_revision(doc, "Paid (final)")
	B.log(doc, _("Marked as paid and final"), doc.payment_reference)
	for d in SITE_DOCTYPES:
		frappe.db.set_value(d, {"ra_bill": doc.name}, "status", "Billed")
	return _saved(doc)


# ---------------------------------------------------------------- variation orders
def _vo(name):
	project = frappe.db.get_value("RA Variation Order", name, "ra_project") if isinstance(name, str) else None
	if not project:
		frappe.throw(_("Variation order not found"), frappe.DoesNotExistError)
	need_whole_project(project)
	B.lock_project(project)
	doc = frappe.get_doc("RA Variation Order", name)
	if doc.status != "Draft":
		frappe.throw(_("An approved variation order cannot change"))
	return doc


def _slab(item, base, rate):
	"""The item that carries the quantity beyond 10% of base at this rate. It is made when it does not exist"""
	for x in frappe.get_all("RA BOQ Item", filters={"base_item": base, "rate_slab": "Beyond 10%"}, fields=["name", "rate"], limit_page_length=0):
		if abs(flt(x.rate) - rate) < 0.005:
			return x.name
	return guard.insert(frappe.get_doc({
		"doctype": "RA BOQ Item", "item_code": boq.next_code(item.town), "town": item.town, "section_code": item.section_code, "section": item.section,
		"boq_no": item.boq_no, "item_name": item.item_name, "description": item.description, "uom": item.uom, "original_qty": 0, "rate": rate,
		"rate_slab": "Beyond 10%", "is_non_boq": 1, "base_item": base, "milestone_template": item.milestone_template, "stages_assumed": item.stages_assumed,
	})).name


def _vo_lines(doc, given, towns):
	"""Existing item: boq_item, qty_change, rate_beyond. New item: town, item_name, uom, rate, milestone_template, qty_change.
	From a sheet also beyond_qty: this quantity goes to rate_beyond as it is, without the 10% split of the app"""
	for x in given:
		x = _obj(x)
		qty, why = _num(x.get("qty_change"), "Quantity change"), _str(x.get("reason"), 500)
		exact, beyond = _num(x.get("beyond_qty"), "Quantity beyond 10%"), _num(x.get("rate_beyond"), "Approved rate beyond 10%")
		if not qty and not exact:
			frappe.throw(_("Enter the quantity change"))
		if beyond < 0 or exact and not beyond:
			frappe.throw(_("The rate must be above zero"))
		if not x.get("boq_item"):
			town = x.get("town")
			if town not in towns:
				frappe.throw(_("Town not found"))
			name, about = _str(x.get("item_name"), 140), _str(x.get("description"), 500)
			guess = "description" in x and not x.get("milestone_template")
			template = boq.guess_template(name, about) if guess else _str(x.get("milestone_template")) or "Full"
			near = frappe.db.get_value("RA BOQ Item", {"name": _str(x.get("like")), "town": town}, ["section_code", "section"], as_dict=True) if x.get("like") else None
			if not frappe.db.exists("RA Milestone Template", template):
				frappe.throw(_("Unknown payment stages: {0}").format(template))
			item = guard.insert(frappe.get_doc({
				"doctype": "RA BOQ Item", "item_code": boq.next_code(town), "town": town, "section_code": near.section_code if near else "Z", "section": near.section if near else "Added by variation order",
				"boq_no": "Non-BOQ", "item_name": name, "description": about, "uom": _str(x.get("uom")) or "Nos", "original_qty": 0, "rate": _num(x.get("rate"), "Rate"),
				"rate_slab": "Up to 10%" if exact else "Base", "is_non_boq": 1, "milestone_template": template, "stages_assumed": int(guess),
			}))
			if qty:
				doc.append("items", dict(boq_item=item.name, qty_change=qty, amount=0, reason=why))
			if exact:
				doc.append("items", dict(boq_item=_slab(item, item.name, beyond), qty_change=exact, amount=0, reason=why))
			continue
		code = _str(x["boq_item"])
		item = frappe.db.get_value("RA BOQ Item", code, "*", as_dict=True)
		if not item or item.town not in towns:
			frappe.throw(_("{0} is not an item of this project").format(code))
		parts = [(code, qty)] if qty else []
		if exact:
			parts.append((code if abs(beyond - flt(item.rate)) < 0.005 else _slab(item, item.base_item or code, beyond), exact))
		elif beyond and qty > 0:
			if item.base_item or not flt(item.original_qty):
				frappe.throw(_("A rate beyond 10% is possible only on an item of the original BOQ"))
			c = B.load_town(item.town)
			# lines already in this draft count as if approved, so a second line continues the slab
			mine = dict(vo_no=doc.vo_no, status="Approved", items=[dict(boq_item=i.boq_item, qty_change=flt(i.qty_change)) for i in doc.items])
			a, b = engine.split_variation(c["items"], [*c.vos, mine], code, qty)
			parts = [(code, a)] if a else []
			if b:
				parts.append((_slab(item, code, beyond), b))
		for boq_item, q in parts:
			doc.append("items", dict(boq_item=boq_item, qty_change=q, amount=0, reason=why))


def _result_below_zero(doc):
	"""Items whose approved quantity would go below zero with this order"""
	change = {}
	for x in doc.items:
		change[x.boq_item] = change.get(x.boq_item, 0) + flt(x.qty_change)
	names = list(change) or [""]
	items = frappe.get_all("RA BOQ Item", filters={"name": ["in", names]}, fields=["name as item_code", "item_name", "original_qty"], limit_page_length=0)
	ap = engine.approved_qty(items, [v for v in B.load_vos(doc.ra_project) if v.name != doc.name])
	return [f"{i.item_code} {i.item_name}: {engine.r4(ap[i.item_code] + change[i.item_code]):g}" for i in items if ap[i.item_code] + change[i.item_code] < -1e-4]


def _refuse_below_zero(doc):
	bad = _result_below_zero(doc)
	if bad:
		guard.stop([_("Approved quantity cannot go below zero"), *bad])


@frappe.whitelist(methods=["POST"])
def save_variation(data: dict | str):
	"""data: name or ra_project, title, reference, order_date. items replaces the lines of a draft, add appends lines."""
	need("bill")
	data = _obj(data)
	if data.get("name"):
		doc = _vo(data["name"])
	else:
		project = need_whole_project(data.get("ra_project"))
		B.lock_project(project)
		last = frappe.get_all("RA Variation Order", filters={"ra_project": project}, pluck="vo_no", order_by="vo_no desc", limit_page_length=1)
		doc = frappe.get_doc({"doctype": "RA Variation Order", "ra_project": project, "vo_no": (last[0] if last else 0) + 1, "status": "Draft"})
	for f, limit in (("title", 140), ("reference", 140)):
		if f in data:
			doc.set(f, _str(data[f], limit))
	if data.get("source"):
		doc.source_file = _str(data["source"], 140)
	if "order_date" in data:
		doc.order_date = _date(data["order_date"], "Date")
	if not doc.title:
		frappe.throw(_("Enter the title"))
	towns = set(frappe.get_all(masters.TOWN, filters={"project_name": doc.ra_project}, pluck="name", limit_page_length=0))
	before = {x.boq_item for x in doc.items}
	if "items" in data:
		doc.set("items", [])
		_vo_lines(doc, _obj(data["items"], list), towns)
	if data.get("add"):
		_vo_lines(doc, _obj(data["add"], list), towns)
	_refuse_below_zero(doc)
	guard.insert(doc) if doc.is_new() else guard.save(doc)
	_remove_unused(before - {x.boq_item for x in doc.items})
	return _done(doc.ra_project, vo=doc.name)


def _remove_unused(codes):
	"""Items that a draft order created, when no order needs them any more"""
	base = {c: frappe.db.get_value("RA BOQ Item", c, "base_item") for c in codes}
	# the items beyond 10% first: a base item goes only when nothing belongs to it
	for code in [*sorted(c for c in codes if base[c]), *sorted({c for c in codes if not base[c]} | {b for b in base.values() if b})]:
		item = frappe.db.get_value("RA BOQ Item", code, ["is_non_boq", "original_qty"], as_dict=True)
		if item and item.is_non_boq and not flt(item.original_qty) and not frappe.db.exists("RA Variation Item", {"boq_item": code}) \
				and not any(frappe.db.exists(d, {"boq_item": code}) for d in ("RA Bill Item", "RA Bill Hold", "RA Measurement", "RA Contract Link")) \
				and not frappe.db.exists("RA BOQ Item", {"base_item": code}):
			guard.delete("RA BOQ Item", code)


@frappe.whitelist(methods=["POST"])
def approve_variation(name: str):
	need("piu")
	doc = _vo(name)
	if not doc.items:
		frappe.throw(_("Add the lines of this order first"))
	_refuse_below_zero(doc)
	doc.status, doc.approved_by, doc.approved_on = "Approved", frappe.session.user, now_datetime()
	guard.save(doc)
	towns = sorted({frappe.db.get_value("RA BOQ Item", x.boq_item, "town") for x in doc.items})
	B.rebuild_open(towns, _("{0} approved. Bill calculated again").format(f"VO-{doc.vo_no}"))
	above = []
	for t in towns:
		c = B.load_town(t)
		above += [dict(boq_item=x["boq_item"], stage_idx=x["stage_idx"], qty=-x["this_qty"], amount=-x["this_amount"])
			for x in engine.recovery_lines(c["items"], c.vos, c.bills, t, c.tpl)]
	return _done(doc.ra_project, vo=doc.name, above=above)


@frappe.whitelist(methods=["POST"])
def delete_variation(name: str):
	need("bill")
	doc = _vo(name)
	codes = {x.boq_item for x in doc.items}
	guard.delete("RA Variation Order", doc.name)
	_remove_unused(codes)
	return _done(doc.ra_project)


# ---------------------------------------------------------------- setup
@frappe.whitelist(methods=["POST"])
def save_rules(project: str, data: dict | str):
	need("bill")
	need_whole_project(project)
	B.lock_project(project)
	data = _obj(data)
	doc = masters.contract(project)
	for f, options in (("excess_rule", ("Hold", "Block")), ("road_sheets", ("Separate", "Combined"))):
		if f in data:
			if data[f] not in options:
				frappe.throw(_("Choose one of: {0}").format(", ".join(options)))
			doc.set(f, data[f])
	for f, label in (("road_deduction", "Road thickness"), ("untested_limit", "Untested pipe limit")):
		if f in data:
			doc.set(f, _num(data[f], label))
	if "include_provisional" in data:
		doc.include_provisional = int(bool(cint(data["include_provisional"])))
	if "deductions" in data:
		doc.set("deductions", _deductions(_obj(data["deductions"], list)))
	guard.save(doc)  # RAContract.on_update rebuilds the open bills
	return _done(project)


@frappe.whitelist(methods=["POST"])
def set_open_point(name: str, closed: int):
	need("bill")
	doc = frappe.get_doc("RA Open Point", name)
	need_project(doc.ra_project)
	doc.closed = int(bool(closed))
	guard.save(doc)
	return _done(doc.ra_project)
