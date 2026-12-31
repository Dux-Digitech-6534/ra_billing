# Copyright (c) 2026, DUX Digitech. All rights reserved.
import frappe
from frappe import _
from frappe.model.document import Document


def is_used(name):
	"""In a measurement, a bill, or on hold in a bill"""
	return any(frappe.db.exists(d, {"boq_item": name}) for d in ("RA Bill Item", "RA Bill Hold", "RA Measurement"))


class RABOQItem(Document):
	FROZEN = ("rate", "royalty_rate", "town", "milestone_template", "original_qty", "base_item", "rate_slab")

	def validate(self):
		if not (self.item_name or "").strip():
			frappe.throw(_("Enter the item description"))
		if float(self.rate or 0) <= 0:
			frappe.throw(_("The rate must be above zero"))
		if float(self.original_qty or 0) < 0:
			frappe.throw(_("The quantity cannot be below zero"))
		if not 0 <= float(self.royalty_rate or 0) < float(self.rate):
			frappe.throw(_("The royalty must be zero or more, and less than the rate"))
		if self.base_item:
			base = frappe.db.get_value("RA BOQ Item", self.base_item, ["town", "base_item"], as_dict=True)
			if not base or base.town != self.town or base.base_item or self.base_item == self.name:
				frappe.throw(_("The base item must be a base item of the same town"))
		old = self.get_doc_before_save()
		if not old:
			return
		num = ("rate", "royalty_rate", "original_qty")
		same = lambda f: abs(float(old.get(f) or 0) - float(self.get(f) or 0)) < 1e-9 if f in num else (old.get(f) or "") == (self.get(f) or "")
		changed = [f for f in self.FROZEN if not same(f)]
		if changed and is_used(self.name):
			frappe.throw(_("{0} is already used. {1} cannot change. Change the quantity with a variation order").format(
				self.name, ", ".join(_(self.meta.get_label(f)) for f in changed)))

	def on_trash(self):
		if not frappe.flags.ra_cleanup and is_used(self.name):
			frappe.throw(_("{0} is already used and cannot be deleted").format(self.name))
