# Copyright (c) 2026, DUX Digitech. All rights reserved.
import frappe
from frappe import _
from frappe.model.document import Document

from ra_billing import masters
from ra_billing.engine import r2, r4
from ra_billing.guard import is_internal, refuse


class RAVariationOrder(Document):
	def autoname(self):
		self.name = f"{masters.contract(self.ra_project).package_code}-VO-{int(self.vo_no or 0)}"

	def validate(self):
		old = self.get_doc_before_save()
		if not is_internal():
			if self.is_new() and (self.status or "Draft") != "Draft":
				refuse(_("A new variation order starts as a draft"))
			if old and old.status == "Approved":
				refuse(_("An approved variation order cannot change"))
			if old and old.status != self.status:
				refuse(_("Approve the order on the RA Billing page"))
		if self.is_new() and int(self.vo_no or 0) < 1:
			frappe.throw(_("Enter the order number"))
		if old and (old.vo_no != self.vo_no or old.ra_project != self.ra_project):
			frappe.throw(_("The number and project of a variation order cannot change"))
		if not frappe.flags.ra_seeding:
			self.set_amounts()

	def set_amounts(self):
		"""Amounts are always quantity x rate. Orders loaded from the client files keep their printed amounts."""
		towns = set(frappe.get_all(masters.TOWN, filters={"project_name": self.ra_project}, pluck="name"))
		for x in self.items:
			item = frappe.db.get_value("RA BOQ Item", x.boq_item, ["town", "rate"], as_dict=True)
			if not item or item.town not in towns:
				frappe.throw(_("{0} is not an item of this project").format(x.boq_item))
			x.qty_change = r4(x.qty_change)
			if not x.qty_change:
				frappe.throw(_("Enter the quantity change of {0}").format(x.boq_item))
			if self.status != "Approved":
				x.amount = r2(x.qty_change * float(item.rate))

	def on_trash(self):
		if self.status == "Approved" and not frappe.flags.ra_cleanup:
			refuse(_("An approved variation order cannot be deleted"))
