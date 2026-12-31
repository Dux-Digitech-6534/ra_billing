# Copyright (c) 2026, DUX Digitech. All rights reserved.
import frappe
from frappe import _
from frappe.model.document import Document

from ra_billing import masters


class RAContract(Document):
	"""Billing details of one Site Project"""

	def before_insert(self):
		if not self.site_project or not frappe.db.exists(masters.PROJECT, self.site_project):
			frappe.throw(_("Choose the project from the list. A new project is added in {0}, not here").format(masters.PROJECT))
		self.package_code = masters.free_package_code(self.site_project or "")

	def validate(self):
		old = self.get_doc_before_save()
		if old and (old.site_project != self.site_project or old.package_code != self.package_code):
			frappe.throw(_("The project of a contract cannot change"))
		for f, high in (("road_deduction", 2), ("untested_limit", 100)):
			if not 0 <= float(self.get(f) or 0) <= high:
				frappe.throw(_("{0} must be between 0 and {1}").format(_(self.meta.get_label(f)), high))
		for d in self.deductions:
			if not 0 <= float(d.percent or 0) <= 100 or float(d.fixed_amount or 0) < 0:
				frappe.throw(_("Check the deduction rate of {0}").format(d.head))
		self.check_towns(old)
		self.check_links()

	def check_towns(self, old):
		before, seen, codes = {x.town: x for x in old.towns} if old else {}, set(), set()
		for x in self.towns:
			if masters.project_of(x.town) != self.site_project:
				frappe.throw(_("{0} is not a town of {1}").format(masters.town_name(x.town), self.site_project))
			x.short_code = masters.check_code(x.short_code, x.town)
			if x.town in seen or x.short_code in codes:
				frappe.throw(_("{0} is there twice").format(masters.town_name(x.town) if x.town in seen else x.short_code))
			seen.add(x.town)
			codes.add(x.short_code)
			if any(float(x.get(f) or 0) < 0 for f in masters.VALUES):
				frappe.throw(_("The contract value and its parts cannot be below zero"))
			if x.town in before and before[x.town].short_code != x.short_code and frappe.db.exists("RA BOQ Item", {"town": x.town}):
				frappe.throw(_("The code cannot change after the BOQ is loaded"))
		for t in before:
			if t not in seen and frappe.db.exists("RA BOQ Item", {"town": t}):
				frappe.throw(_("{0} has a BOQ. Its row cannot be removed").format(masters.town_name(t)))

	def check_links(self):
		from ra_billing.bills import LINK_KEY
		from ra_billing.engine import ROLES

		seen = set()
		for x in self.links:
			if x.link_key not in ROLES and not LINK_KEY.fullmatch(x.link_key or ""):
				frappe.throw(_("Unknown linked quantity: {0}").format(x.link_key))
			if (x.town, x.link_key) in seen:
				frappe.throw(_("{0} is linked twice").format(x.link_key))
			seen.add((x.town, x.link_key))
			if x.do_not_bill:
				x.boq_item = None
			elif not x.boq_item:
				frappe.throw(_("Choose a BOQ item for {0}").format(x.link_key))
			else:
				item = frappe.db.get_value("RA BOQ Item", x.boq_item, ["town", "base_item"], as_dict=True)
				if not item or item.town != x.town or item.base_item:
					frappe.throw(_("{0} is not a base item of this town").format(x.boq_item))

	def on_update(self):
		# the open bills follow the billing rules and the linked quantities, wherever these were changed
		if self.flags.in_insert or frappe.flags.ra_no_rebuild:
			return
		old = self.get_doc_before_save()
		if not old:
			return
		from ra_billing.bills import rebuild_open

		pick = lambda d, t: sorted((x.link_key, x.boq_item or "", int(x.do_not_bill or 0)) for x in d.links if x.town == t)
		every = any(old.get(f) != self.get(f) for f in ("excess_rule", "road_deduction"))
		rebuild_open([x.town for x in self.towns if every or pick(old, x.town) != pick(self, x.town)])

	def on_trash(self):
		if not frappe.flags.ra_cleanup and any(frappe.db.exists("RA BOQ Item", {"town": x.town}) for x in self.towns):
			frappe.throw(_("This contract has a BOQ. It cannot be deleted"))
