# Copyright (c) 2026, DUX Digitech. All rights reserved.
"""BOQ helpers: item codes, section codes, payment stages guessed from the description"""
import re
import string

import frappe
from frappe import _

from ra_billing import engine, guard, masters
from ra_billing.rows import number


def next_code(town):
	"""ZZA-012 after ZZA-011"""
	high = 0
	for name in frappe.get_all("RA BOQ Item", filters={"town": town}, pluck="name", limit_page_length=0):
		m = re.search(r"-(\d+)$", name)
		high = max(high, int(m[1])) if m else high
	return f"{masters.code_of(town)}-{high + 1:03d}"


def section_code(existing, name):
	"""existing: {code: section name}. Returns a code and adds it."""
	for code, n in existing.items():
		if n == name:
			return code
	letters = [c for c in string.ascii_uppercase if c != "Z"]
	for code in [*letters, *(f"Y{i:02d}" for i in range(1, 100))]:
		if code not in existing:
			existing[code] = name
			return code
	frappe.throw(_("Too many sections in this BOQ"))


def sections_of(town):
	rows = frappe.get_all("RA BOQ Item", filters={"town": town}, fields=["section_code", "section"], limit_page_length=0)
	return {r.section_code or "": r.section or "" for r in rows}


def guess_template(name, description=""):
	"""Same rules as the page of the kit. A person can change the stages until the item is used."""
	d = name.lower()
	s = f"{description} {name}".lower()
	has = lambda *words: any(w in s for w in words)
	if "boundary wall" in s:
		return "Boundary Wall"
	if "door to door" in s:
		return "Survey"
	# a single or double chamber is a kind of air valve, not a chamber to build
	s = re.sub(r"(single\W*|double\W*)+chamber", " ", s)
	if has("prime coat", "tack coat", "bitumen", "welding", "portable"):
		return "Full"
	if has("chamber", "refilling", "earth work", "excavation in", "dismantling"):
		return "Full"
	if re.search(r"sump ?well|clear water sump", d):
		return "Sump"
	if re.search(r"\boht\b|over ?head tank", s) and re.search(r"\bkl\b", s):
		return "Overhead Tank"
	if re.search(r"k-?9\b|kg/sq|hdpe pipe|di pipe|ductile iron.*pipe", s) and not has("valve", "ferrule", "meter box"):
		return "Pipe"
	# pipes of another material. A short piece for a casing, a railing or a vent is not a pipeline
	if engine.pipe_kind(name, description) and re.search(r"\bpipes?\b", s) and re.search(r"\b\d{2,4} ?mm", s) and has("laying", "jointing") \
			and not has("casing", "encas", "sleeve", "railing", "vent", "valve", "ferrule", "meter", "mdpe", "culvert", "flanged", "collar"):
		return "Pipe"
	if has("valve", "flow meter", "ferrule", "mdpe", "transformer", "feeder", "scada", "water meter", "pump set"):
		return "Equipment"
	return "Full"


def is_town_used(town):
	"""Site data, a bill, or a line in a variation order"""
	if any(frappe.db.exists(d, {"town": town}) for d in ("RA Bill", "RA Site Entry", "RA Measurement")):
		return True
	items = frappe.get_all("RA BOQ Item", filters={"town": town}, pluck="name", limit_page_length=0)
	return bool(items) and bool(frappe.db.exists("RA Variation Item", {"boq_item": ["in", items]}))


def clear_town(town):
	"""Removes an unused BOQ. The caller has checked is_town_used()."""
	if frappe.db.exists("RA Contract Link", {"town": town}):
		doc = masters.contract(masters.project_of(town))
		doc.links = [x for x in doc.links if x.town != town]
		guard.save(doc)
	frappe.db.delete("RA BOQ Item", {"town": town})
	frappe.db.delete("RA Provisional Sum", {"town": town})


def clean_sections(sections):
	"""Checks the rows parsed by the page. Returns (work sections, provisional rows)"""
	if not isinstance(sections, list) or not sections:
		frappe.throw(_("No BOQ items to import"))
	errors, work, prov, count = [], [], [], 0
	for s in sections:
		if not isinstance(s, dict) or s.get("kind") not in ("work", "prov", "skip"):
			frappe.throw(_("Choose how to import each section"))
		if s["kind"] == "skip":
			continue
		title = str(s.get("name") or "General").strip()[:140] or "General"
		rows = []
		for x in s.get("items") or []:
			count += 1
			if count > 3000:
				frappe.throw(_("A BOQ can have up to 3,000 items"))
			if not isinstance(x, dict):
				frappe.throw(_("The BOQ rows could not be read"))
			label = str(x.get("no") or "–").strip()[:140]
			name = re.sub(r"\s+", " ", str(x.get("name") or "")).strip()
			qty, rate = number(x.get("qty")), number(x.get("rate"))
			if not name:
				errors.append(_("Item {0}: description missing").format(label))
			if qty is None or rate is None or qty < 0 or rate < 0:
				errors.append(_("Item {0}: quantity and rate must be numbers, zero or more").format(label))
				continue
			if s["kind"] == "work" and not rate:
				errors.append(_("Item {0}: rate missing").format(label))
			rows.append(dict(no=label, name=name[:200], description=str(x.get("description") or "").strip()[:2000],
				uom=str(x.get("uom") or "Nos").strip()[:140] or "Nos", qty=qty, rate=rate))
		if s["kind"] == "prov":
			prov += rows
		elif rows:
			work.append((title, rows))
	seen = set()
	for x in prov:
		if engine.r2(x["qty"] * x["rate"]) <= 0:
			errors.append(_("Provisional sum {0}: amount missing").format(x["no"]))
		if x["no"] in seen:
			errors.append(_("Provisional sum number {0} is there twice").format(x["no"]))
		seen.add(x["no"])
	if errors:
		guard.stop(errors[:50], _("The BOQ was not imported"))
	if not work and not prov:
		frappe.throw(_("No BOQ items to import"))
	return work, prov
