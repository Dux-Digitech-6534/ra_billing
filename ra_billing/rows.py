# Copyright (c) 2026, DUX Digitech. All rights reserved.
"""Rules for site rows. The page runs the same rules first; the server never trusts that.

Only the fields named here are read from a row. Anything else a request carries, such as a name or an Aadhaar
number, is dropped before it can reach the database."""
import math
import re

import frappe
from frappe import _
from frappe.utils import getdate, today

from ra_billing import engine

MAX_ROWS = 2000
PIPES = engine.PIPES
BASIS = ("Soil only", "Total with CC")
KINDS = ("Pipe laying", "Pipe testing", "Road restoration", "House connection")

# fieldname: (label, type, needed). d date, n number, t text, s choice
_LOC = {"zone": ("Zone", "t", 0), "from_node": ("From", "t", 0), "to_node": ("To", "t", 0)}
_CC = {
	"cc_length": ("CC breaking length (m)", "n", 0),
	"cc_width": ("CC breaking width (m)", "n", 0),
	"cc_depth": ("CC breaking depth (m)", "n", 0),
}
_DATE = {"entry_date": ("Date", "d", 1)}
_REM = {"remark": ("Remark", "t", 0)}
COLUMNS = {
	"Pipe laying": {
		**_DATE, **_LOC,
		"pipe_type": ("Pipe type", "s", 1),
		"dia": ("Dia (mm)", "n", 1),
		"length": ("Length (m)", "n", 1),
		**_CC,
		"soil_width": ("Soil trench width (m)", "n", 0),
		"soil_depth": ("Soil trench depth (m)", "n", 0),
		"depth_basis": ("Soil depth given as", "s", 0),
		"soft_length": ("Soft rock length (m)", "n", 0),
		"soft_width": ("Soft rock width (m)", "n", 0),
		"soft_depth": ("Soft rock depth (m)", "n", 0),
		"hard_length": ("Hard rock length (m)", "n", 0),
		"hard_width": ("Hard rock width (m)", "n", 0),
		"hard_depth": ("Hard rock depth (m)", "n", 0),
		**_REM,
	},
	"Pipe testing": {
		**_DATE, **_LOC,
		"pipe_type": ("Pipe type", "s", 1),
		"dia": ("Dia (mm)", "n", 1),
		"length": ("Length (m)", "n", 1),
		**_REM,
	},
	"Road restoration": {
		**_DATE, **_LOC,
		"dia": ("Dia (mm)", "t", 0),
		"length": ("Length (m)", "n", 1),
		"width": ("Width (m)", "n", 1),
		"crm_thickness": ("CRM thickness (m)", "n", 0),
		"dlc_thickness": ("DLC thickness (m)", "n", 0),
		"pqc_thickness": ("PQC thickness (m)", "n", 0),
		"paver_new": ("New paver block (sqm)", "n", 0),
		"paver_removed": ("Paver block removed (sqm)", "n", 0),
		"paver_relaid": ("Old paver relaid (sqm)", "n", 0),
		**_REM,
	},
	"House connection": {
		**_DATE,
		"connection_no": ("Connection no.", "t", 0),
		"ward": ("Ward", "t", 0),
		"dia": ("Saddle size (mm)", "n", 1),
		"mdpe_length": ("MDPE length (m)", "n", 1),
		"length": ("Excavation length (m)", "n", 0),
		"soil_width": ("Excavation width (m)", "n", 0),
		"soil_depth": ("Excavation depth (m)", "n", 0),
		**_CC, **_REM,
	},
}
ENTRY_FIELDS = tuple(dict.fromkeys(f for c in COLUMNS.values() for f in c))
MEASURE_TEXT = {"zone": "Zone", "from_node": "From", "to_node": "To", "mb_no": "MB number", "mb_page": "MB page", "remark": "Remark"}
MEASURE_FIELDS = ("measurement_date", "boq_item", "stage_idx", "qty", "length", "breadth", "height", *MEASURE_TEXT)
_AADHAAR = re.compile(r"(?<!\d)[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}(?!\d)")


def number(v):
	"""float, or None when the value is not a number"""
	if v is None or v == "":
		return 0.0
	if isinstance(v, bool):
		return None
	if isinstance(v, str):
		v = v.replace(",", "").strip()
		if not re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?", v, re.I):
			return None
	try:
		v = float(v)
	except (TypeError, ValueError):
		return None
	return engine.r4(v) if math.isfinite(v) and abs(v) < 1e9 else None


def text(v, label, errors, limit=140):
	if v is None or isinstance(v, (dict, list)):
		return ""
	if isinstance(v, float) and v.is_integer():
		v = int(v)
	s = re.sub(r"\s+", " ", str(v)).strip()
	if len(s) > limit:
		errors.append(_("{0} is too long. The limit is {1} characters").format(_(label), limit))
	if _AADHAAR.search(s):
		errors.append(_("{0} has a 12 digit number. Do not enter Aadhaar numbers here").format(_(label)))
	return s


def date(v, errors):
	if not v:
		errors.append(_("Date missing"))
		return None
	try:
		d = getdate(v)
	except Exception:
		d = None
	if not d:
		errors.append(_("Date is not valid"))
		return None
	if d > getdate(today()):
		errors.append(_("Date is in the future"))
	return str(d)


def role_name(role):
	p = role.split(":")
	if p[0] == "pipe":
		return f"{p[1]} pipe {p[2]} mm, {'laying' if p[3] == 'lay' else 'testing'}"
	if p[0] == "fer":
		return f"Tapping ferrule {p[1]} mm"
	return engine.ROLES.get(role, role)


def clean_entry(row):
	"""(values for RA Site Entry, errors, warnings)"""
	errors, warnings = [], []
	kind = row.get("entry_type")
	if kind not in COLUMNS:
		return {}, [_("Unknown type of entry")], []
	out = {"entry_type": kind}
	for f, (label, ty, need) in COLUMNS[kind].items():
		v = row.get(f)
		if ty == "d":
			out[f] = date(v, errors)
			continue
		if ty == "n":
			n = number(v)
			if n is None:
				errors.append(_("{0} is not a number").format(_(label)))
				n = 0.0
			elif n < 0:
				errors.append(_("{0} is below zero").format(_(label)))
			elif need and not n:
				errors.append(_("{0} missing").format(_(label)))
			out[f] = n
			continue
		if ty == "s":
			options = PIPES if f == "pipe_type" else BASIS
			v = v or ("" if need else options[0])
			if v not in options:
				errors.append(_("{0} missing").format(_(label)) if not v else _("{0} must be one of: {1}").format(_(label), ", ".join(options)))
			out[f] = v if v in options else ""
			continue
		out[f] = text(v, label, errors, 500 if f == "remark" else 140)
	if kind != "Road restoration":
		out["dia"] = f"{out['dia']:g}"
	# a field of another type must not stay behind when a row is edited
	for f in ENTRY_FIELDS:
		out.setdefault(f, "Soil only" if f == "depth_basis" else 0 if f not in ("zone", "from_node", "to_node", "pipe_type", "connection_no", "ward", "remark") else "")
	if errors:
		return out, errors, warnings

	def part(name, *keys):
		got = [out[k] > 0 for k in keys]
		if any(got) and not all(got):
			errors.append(_("{0}: length, width and depth are all needed").format(_(name)))

	if kind == "Pipe laying":
		if not any(out[k] for k in ("soil_width", "soil_depth", "cc_length", "soft_length", "hard_length")):
			warnings.append(_("No trench size: excavation, refilling and carriage are not calculated"))
		elif not out["soil_width"] or not out["soil_depth"]:
			errors.append(_("Soil trench width or depth missing"))
		part("CC breaking", "cc_length", "cc_width", "cc_depth")
		part("Soft rock", "soft_length", "soft_width", "soft_depth")
		part("Hard rock", "hard_length", "hard_width", "hard_depth")
		if any(out[k] > out["length"] + 1e-6 for k in ("cc_length", "soft_length", "hard_length")):
			warnings.append(_("Breaking or rock length is more than the pipe length"))
	elif kind == "House connection":
		part("Excavation", "length", "soil_width", "soil_depth")
		part("CC breaking", "cc_length", "cc_width", "cc_depth")
	elif kind == "Road restoration" and not any(
		out[k] for k in ("crm_thickness", "dlc_thickness", "pqc_thickness", "paver_new", "paver_removed", "paver_relaid")
	):
		errors.append(_("Give at least one thickness or paver area"))
	if not errors and any(x["role"] in ("refill", "soil") and x["qty"] < -1e-9 for x in engine.derive(out)):
		errors.append(_("Excavation is less than the pipe or CC volume"))
	return out, errors, warnings


def clean_measurement(row, town, items=None, stages=None):
	"""(values for RA Measurement, errors). items and stages save a query per row in a bulk upload."""
	errors = []
	out = {"measurement_date": date(row.get("measurement_date") or row.get("entry_date"), errors)}
	code = row.get("boq_item")
	if items is None:
		found = frappe.db.get_value("RA BOQ Item", code, ["town", "milestone_template"], as_dict=True) if isinstance(code, str) and code else None
		items = {code: found.milestone_template} if found and found.town == town else {}
	if code not in items:
		return out, [*errors, _("BOQ item not found: {0}").format(str(code or "")[:60])]
	names = (stages or {}).get(items[code]) or frappe.get_all(
		"RA Milestone Stage", filters={"parent": items[code], "parenttype": "RA Milestone Template"}, pluck="stage_name", order_by="idx", limit_page_length=0
	)
	try:
		st = int(row.get("stage_idx") if row.get("stage_idx") not in (None, "") else -1)
	except (TypeError, ValueError):
		st = -1
	if not 0 <= st < len(names):
		errors.append(_("Stage must be one of: {0}").format(", ".join(names)))
		st = 0
	out.update(boq_item=code, stage_idx=st, stage_name=names[st] if names else "")
	size = {}
	for f, label in (("length", "Length"), ("breadth", "Breadth"), ("height", "Height or depth"), ("qty", "Quantity")):
		n = number(row.get(f))
		if n is None:
			errors.append(_("{0} is not a number").format(_(label)))
			n = 0.0
		elif n < 0:
			errors.append(_("{0} is below zero").format(_(label)))
		size[f] = n
	if size["length"]:
		size["qty"] = engine.r4(size["length"] * (size["breadth"] or 1) * (size["height"] or 1))
	elif size["breadth"] or size["height"]:
		errors.append(_("Give the length together with breadth and height"))
	if not size["qty"] > 0 and not errors:
		errors.append(_("Quantity must be above zero"))
	out.update(size)
	for f, label in MEASURE_TEXT.items():
		out[f] = text(row.get(f), label, errors, 500 if f == "remark" else 140)
	return out, errors


def _nrm(s):
	return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _g(v):
	return f"{engine.r4(v):g}"


def duplicate_key(r):
	"""Two rows with the same key are the same work"""
	if r.get("boq_item"):
		return ("O", str(r["measurement_date"]), r["boq_item"], int(r["stage_idx"]), _g(r["qty"]), _nrm(r.get("zone")))
	if r["entry_type"] == "House connection":
		return ("H", str(r["entry_date"]), _nrm(r.get("ward")), str(r.get("dia")), _g(r.get("mdpe_length")), _g(r.get("length")), _g(r.get("cc_length")))
	return (r["entry_type"], r.get("pipe_type") or "", str(r["entry_date"]), _nrm(r.get("from_node")), _nrm(r.get("to_node")), str(r.get("dia") or ""), _g(r.get("length")))


def saved_keys(town):
	"""{key: number of saved rows}"""
	out = {}
	for dt, fields in (
		("RA Site Entry", ["entry_type", "entry_date", "pipe_type", "from_node", "to_node", "dia", "length", "ward", "mdpe_length", "cc_length"]),
		("RA Measurement", ["measurement_date", "boq_item", "stage_idx", "qty", "zone"]),
	):
		for r in frappe.get_all(dt, filters={"town": town}, fields=fields, limit_page_length=0):
			k = duplicate_key(r)
			out[k] = out.get(k, 0) + 1
	return out


def changes(kind, old, new):
	"""['Length (m) 200 to 190'] for the bill history"""
	out = []
	cols = COLUMNS[kind] if kind else {
		"measurement_date": ("Date", "d", 1), "stage_name": ("Stage", "t", 1), "boq_item": ("BOQ item", "t", 1),
		"length": ("Length", "n", 0), "breadth": ("Breadth", "n", 0), "height": ("Height or depth", "n", 0), "qty": ("Quantity", "n", 1),
		**{f: (label, "t", 0) for f, label in MEASURE_TEXT.items()},
	}
	for f, (label, ty, _need) in cols.items():
		a, b = old.get(f), new.get(f)
		if ty == "n":
			a, b = _g(number(a) or 0), _g(number(b) or 0)
		else:
			a, b = str(a or ""), str(b or "")
		if a != b:
			out.append(f"{label} {a or 'blank'} to {b or 'blank'}")
	return out
