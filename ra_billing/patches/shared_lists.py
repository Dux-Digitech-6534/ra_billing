# Copyright (c) 2026, DUX Digitech. All rights reserved.
"""RA Project and RA Town are replaced by Site Project and Town At Project. Takes the old record types and their empty tables away.
It never removes a record: with one single row left it stops and changes nothing. A second run has nothing to do."""
import frappe

OLD = ("RA Town", "RA Project", "RA Town User", "RA Town Link", "RA Project Deduction")


def rows():
	return {d: frappe.db.sql(f"select count(*) from `tab{d}`")[0][0] for d in OLD if frappe.db.table_exists(d, cached=False)}


def execute():
	have = rows()
	if any(have.values()):
		print("RA Billing: the old record types stay, they are not empty:", have)
		return False
	links = [r for r in frappe.get_all("DocField", filters={"options": ["in", OLD], "parent": ["not in", OLD]}, fields=["parent", "fieldname"])]
	if links:
		print("RA Billing: the old record types stay, these fields still point to them:", links)
		return False
	for d in OLD:
		if frappe.db.exists("DocType", d):
			frappe.delete_doc("DocType", d, force=True, ignore_permissions=True)
	for d in have:
		frappe.db.sql_ddl(f"drop table if exists `tab{d}`")
	frappe.clear_cache()
	return True
