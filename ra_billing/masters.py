# Copyright (c) 2026, DUX Digitech. All rights reserved.
"""Projects and towns of the site, and the billing details of a project.

Site Project and Town At Project are two lists of the app "project". HSC and the other apps use the same ones. Every
project and town field of RA Billing links to them, and RA Billing only reads them: nothing is added or changed there.

RA Contract holds what only billing needs: LOA, dates, rules, deductions, and for each town the values and the short code
in item codes and bill numbers. It is made by itself when something is saved first. A project without one works with the usual
rules. It is found by its field site_project: when a Site Project is renamed, that field follows, the name does not.

A User Permission on Site Project or Town At Project counts here as it does everywhere else on the site."""
import re

import frappe
from frappe import _
from frappe.utils import flt

from ra_billing import guard

PROJECT, TOWN, CONTRACT = "Site Project", "Town At Project", "RA Contract"
DEDUCTION_HEADS = ("Retention money", "TDS (income tax)", "TDS under GST", "Labour cess", "Advance recovery")
RULES = {"excess_rule": "Hold", "road_deduction": 0.4, "untested_limit": 20, "road_sheets": "Separate", "include_provisional": 1}
VALUES = ("contract_value", "om_value", "asset_value")


def check_installed():
	for d in (PROJECT, TOWN):
		if not frappe.db.exists("DocType", d):
			frappe.throw(_("RA Billing takes its projects and towns from {0}. Install the app that has it first").format(d))


# ---------------------------------------------------------------- the two lists
def _allowed(doctype, user=None):
	"""Names that User Permissions leave to the user. None: no limit"""
	user = user or frappe.session.user
	if user in ("Administrator", "Guest"):
		return None
	rows = [r for r in (frappe.permissions.get_user_permissions(user) or {}).get(doctype) or [] if not r.get("applicable_for") or str(r.get("applicable_for")).startswith("RA ")]
	return {r.get("doc") for r in rows} if rows else None


def towns(user=None, project=None):
	"""Towns that the user may see: name (the record), town_name, project_name"""
	projects, mine = _allowed(PROJECT, user), _allowed(TOWN, user)
	rows = frappe.get_all(TOWN, filters={"project_name": project} if project else {}, fields=["name", "town_name", "project_name"], order_by="project_name, town_name", limit_page_length=0)
	return [t for t in rows if (projects is None or t.project_name in projects) and (mine is None or t.name in mine)]


def projects(user=None):
	"""Projects that the user may see. A project without towns is there too. A user who is limited to some towns sees their projects"""
	mine, some = _allowed(PROJECT, user), _allowed(TOWN, user)
	have = {t.project_name for t in towns(user)} if some is not None else None
	names = frappe.get_all(PROJECT, pluck="name", order_by="name", limit_page_length=0)
	return [n for n in names if (mine is None or n in mine) and (have is None or n in have)]


def hidden_towns(user=None):
	"""Towns that User Permissions keep from this user"""
	if _allowed(PROJECT, user) is None and _allowed(TOWN, user) is None:
		return set()
	return set(frappe.get_all(TOWN, pluck="name", limit_page_length=0)) - {t.name for t in towns(user)}


def project_of(town):
	return frappe.db.get_value(TOWN, town, "project_name")


def town_name(town):
	return frappe.db.get_value(TOWN, town, "town_name") or town


def refuse_typed(data, *fields):
	"""Projects and towns are chosen, never typed"""
	for f in fields:
		if str(data.get(f) or "").strip():
			frappe.throw(_("The name cannot be typed here. Choose the project from {0} and the town from {1}").format(PROJECT, TOWN))


# ---------------------------------------------------------------- billing details
def contract_of(project):
	"""Name of the contract of a Site Project, or None"""
	return frappe.db.get_value(CONTRACT, {"site_project": project}, "name") if project else None


def rules(project):
	"""The rules of the contract, or the usual ones"""
	row = frappe.db.get_value(CONTRACT, {"site_project": project}, list(RULES), as_dict=True) if project else None
	return frappe._dict(row or RULES, name=project)


def details(project):
	"""The contract, or one that is not saved, so that a new project can be shown"""
	if contract_of(project):
		return frappe.get_doc(CONTRACT, contract_of(project))
	return frappe._dict(name=project, site_project=project, package_code=free_package_code(project), towns=[], links=[], **RULES,
		deductions=[frappe._dict(head=h, type="Deduct", percent=0, fixed_amount=0) for h in DEDUCTION_HEADS])


def contract(project):
	"""The contract to write to. It is made when there is none"""
	if not contract_of(project):
		guard.insert(frappe.get_doc({"doctype": CONTRACT, "site_project": project, **RULES,
			"deductions": [{"head": h, "type": "Deduct", "percent": 0, "fixed_amount": 0} for h in DEDUCTION_HEADS]}))
	return frappe.get_doc(CONTRACT, contract_of(project))


def row_of(town):
	return frappe.db.get_value("RA Contract Town", {"town": town, "parenttype": CONTRACT}, ["name", "parent", "short_code", *VALUES, "boq_source"], as_dict=True)


def ensure_town(town, code=None):
	"""The row of a town in its contract, with a short code. Made when it is missing"""
	row = row_of(town)
	if not row:
		doc = contract(project_of(town))
		doc.append("towns", {"town": town, "short_code": check_code(code) if code else free_town_code(town_name(town))})
		guard.save(doc)
		row = row_of(town)
	return row


def set_town(town, **values):
	doc = contract(project_of(town))
	for x in doc.towns:
		if x.town == town:
			x.update(values)
	guard.save(doc)


def code_of(town):
	"""ABC, in ABC-001 and RA-ABC-09"""
	return ensure_town(town).short_code


def all_rows():
	"""{town: row} of every contract"""
	return {r.town: r for r in frappe.get_all("RA Contract Town", filters={"parenttype": CONTRACT}, fields=["town", "parent", "short_code", *VALUES, "boq_source"], limit_page_length=0)}


def parts_total(row):
	return flt(row.om_value) + flt(row.asset_value)


# ---------------------------------------------------------------- codes
def check_code(code, town=None):
	code = str(code or "").strip().upper()
	if not re.fullmatch(r"[A-Z0-9]{2,5}", code):
		frappe.throw(_("Use 2 to 5 letters or numbers for the code"))
	other = frappe.db.get_value("RA Contract Town", {"short_code": code, "parenttype": CONTRACT}, "town")
	if other and other != town:
		frappe.throw(_("Code {0} is already in use").format(code))
	return code


def free_town_code(name):
	word = re.sub(r"[^A-Z0-9]", "", name.upper())
	base = (word + "TWN")[:3]
	tries = [base, *(base[:2] + c for c in word[3:]), *(f"{base}{n}" for n in range(2, 100))]
	for c in tries:
		if not frappe.db.exists("RA Contract Town", {"short_code": c}):
			return c
	frappe.throw(_("Type a short code for {0}").format(name))


def free_package_code(name):
	"""PKG - 1 becomes PKG-1. It is printed on the bill and is part of the number of a variation order"""
	base = re.sub(r"[^A-Za-z0-9 ._/-]+", "", re.sub(r"\s*-\s*", "-", name)).strip(" ._/-")[:50] or "PROJECT"
	for n in range(1, 100):
		code = base if n == 1 else f"{base}-{n}"
		if not frappe.db.exists(CONTRACT, {"package_code": code}):
			return code
