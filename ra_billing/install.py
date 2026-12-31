# Copyright (c) 2026, DUX Digitech. All rights reserved.
"""Roles and payment stage templates. Safe to run again: records that exist are left as they are."""
import json

import frappe

from ra_billing import guard, masters
from ra_billing.permissions import ROLES

ALL = ("RA Admin", *ROLES.values())


def before_install():
	masters.check_installed()
	# the DocType permissions and the page refer to these roles
	for r in ALL:
		if not frappe.db.exists("Role", r):
			frappe.get_doc({"doctype": "Role", "role_name": r, "desk_access": 1}).insert(ignore_permissions=True)


def after_install():
	before_install()
	make_templates()


def default_templates():
	with open(frappe.get_app_path("ra_billing", "data", "milestone_templates.json"), encoding="utf-8") as f:
		return json.load(f)


def make_templates(rows=None):
	n = 0
	for t in rows or default_templates():
		if not frappe.db.exists("RA Milestone Template", t["template_name"]):
			guard.insert(frappe.get_doc({"doctype": "RA Milestone Template", **t}))
			n += 1
	return n
