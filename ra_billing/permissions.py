# Copyright (c) 2026, DUX Digitech. All rights reserved.
"""Roles and town access. Which towns a user sees is set with User Permissions on Site Project and Town At Project. Every server method and the Desk hooks use these functions."""
import frappe
from frappe import _

from ra_billing import masters

ROLES = {
	"site": "RA Site Engineer",
	"bill": "RA Billing Engineer",
	"pmc": "RA PMC Engineer",
	"piu": "RA PIU Approver",
	"acc": "RA Accounts",
}
ADMIN = ("RA Admin", "System Manager")
ALL_ROLES = (*ADMIN, *ROLES.values())

TOWN_FIELD = {
	"RA BOQ Item": "town",
	"RA Provisional Sum": "town",
	"RA Measurement": "town",
	"RA Site Entry": "town",
	"RA Site Upload": "town",
	"RA Bill": "town",
}
CHILD_OF = {
	"RA Bill Item": "RA Bill",
	"RA Bill Hold": "RA Bill",
	"RA Bill Provisional": "RA Bill",
	"RA Bill Deduction": "RA Bill",
	"RA Bill Log": "RA Bill",
	"RA Bill Revision": "RA Bill",
}


def roles_of(user=None):
	return set(frappe.get_roles(user or frappe.session.user))


def is_admin(user=None):
	user = user or frappe.session.user
	return user == "Administrator" or bool(roles_of(user) & set(ADMIN))


def has_any_role(user=None):
	user = user or frappe.session.user
	if user == "Guest":
		return False
	return user == "Administrator" or bool(roles_of(user) & set(ALL_ROLES))


def has_app_permission():
	return has_any_role()


def need(*keys):
	"""Stops the request unless the user has one of the roles. No key means any RA role."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Please log in"), frappe.PermissionError)
	if not has_any_role():
		frappe.throw(_("You need an RA Billing role to use this"), frappe.PermissionError)
	if not keys or is_admin():
		return
	names = [ROLES[k] for k in keys]
	if not roles_of() & set(names):
		frappe.throw(_("You need this role: {0}").format(_(" or ").join(names)), frappe.PermissionError)


def need_admin(message):
	need()
	if not is_admin():
		frappe.throw(message, frappe.PermissionError)


def forbidden_towns(user=None):
	"""Towns that a User Permission of the site keeps from this user"""
	return masters.hidden_towns(user)


def need_town(town):
	if not town or not isinstance(town, str) or not frappe.db.exists(masters.TOWN, town):
		frappe.throw(_("Choose the town from the list. A new town is added in {0}, not here").format(masters.TOWN), frappe.DoesNotExistError)
	if town in forbidden_towns():
		frappe.throw(_("You do not have access to this town"), frappe.PermissionError)
	return town


def visible_towns(project):
	return [t.name for t in masters.towns(project=project)]


def need_project(project):
	if not project or not isinstance(project, str) or not frappe.db.exists(masters.PROJECT, project):
		frappe.throw(_("Choose the project from the list. A new project is added in {0}, not here").format(masters.PROJECT), frappe.DoesNotExistError)
	if project not in masters.projects():
		frappe.throw(_("You do not have access to this project"), frappe.PermissionError)
	return project


def need_whole_project(project):
	"""For changes that touch every town of the project"""
	need_project(project)
	if len(visible_towns(project)) != frappe.db.count(masters.TOWN, {"project_name": project}):
		frappe.throw(_("You do not have access to every town of this project"), frappe.PermissionError)
	return project


# ---------------------------------------------------------------- Desk hooks
def has_permission(doc, ptype=None, user=None, debug=False):
	"""Frappe v16 needs an explicit True. A hook can only take rights away, never give them."""
	hidden = forbidden_towns(user)
	if not hidden:
		return True
	if doc.doctype == "RA Variation Order":
		codes = [x.boq_item for x in doc.get("items") or [] if x.boq_item]
		return not codes or not frappe.db.exists("RA BOQ Item", {"name": ["in", codes], "town": ["in", list(hidden)]})
	field = TOWN_FIELD.get(doc.doctype)
	return not field or doc.get(field) not in hidden


def query(user=None, doctype=None):
	hidden = forbidden_towns(user)
	if not hidden or not doctype:
		return ""
	towns = ", ".join(frappe.db.escape(t) for t in sorted(hidden))
	if doctype in TOWN_FIELD:
		return f"`tab{doctype}`.`{TOWN_FIELD[doctype]}` not in ({towns})"
	if doctype in ("RA Contract Town", "RA Contract Link"):
		return f"`tab{doctype}`.`town` not in ({towns})"
	if doctype in CHILD_OF:
		parent = CHILD_OF[doctype]
		return f"`tab{doctype}`.`parent` not in (select `name` from `tab{parent}` where `{TOWN_FIELD[parent]}` in ({towns}))"
	col = {"RA Variation Order": "name", "RA Variation Item": "parent"}.get(doctype)
	if col:
		return (
			f"`tab{doctype}`.`{col}` not in (select vi.`parent` from `tabRA Variation Item` vi "
			f"join `tabRA BOQ Item` bi on bi.`name` = vi.`boq_item` where bi.`town` in ({towns}))"
		)
	return ""
