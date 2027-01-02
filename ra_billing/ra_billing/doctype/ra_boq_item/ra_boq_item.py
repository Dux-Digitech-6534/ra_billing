# Copyright (c) 2026, DUX Digitech. All rights reserved.
import frappe
from frappe import _
from frappe.model.document import Document

from ra_billing.guard import LOCKED_BILL, is_internal, refuse


def is_used(name):
	"""In a measurement, a bill, or on hold in a bill"""
	return any(frappe.db.exists(d, {"boq_item": name}) for d in ("RA Bill Item", "RA Bill Hold", "RA Measurement"))


def is_final(name):
	"""In a paid bill or in the opening balance, or on hold there"""
	bills = {p for d in ("RA Bill Item", "RA Bill Hold") for p in frappe.get_all(d, filters={"boq_item": name}, pluck="parent", limit_page_length=0)}
	return bool(bills) and bool(frappe.db.exists("RA Bill", {"name": ["in", list(bills)], "status": ["in", LOCKED_BILL]}))


class RABOQItem(Document):
	FROZEN = ("town", "milestone_template", "base_item", "rate_slab")  # from the first measurement on
	MONEY = ("rate", "royalty_rate", "original_qty", "uom")  # from the first paid bill on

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
		money = [f for f in self.MONEY if not same(f)]
		if money and is_final(self.name):
			frappe.throw(_("{0} is in a paid bill or in the opening balance. {1} cannot change. Change the quantity with a variation order").format(
				self.name, ", ".join(_(self.meta.get_label(f)) for f in money)))
		# bills, orders and the contract value follow only when the change comes from the page
		if money and not is_internal() and (is_used(self.name) or frappe.db.exists("RA Variation Item", {"boq_item": self.name})):
			refuse(_("{0} is already used. Change it on the RA Billing page").format(self.name))
		changed = [f for f in self.FROZEN if not same(f)]
		if changed and is_used(self.name):
			frappe.throw(_("{0} is already used. {1} cannot change. Change the quantity with a variation order").format(
				self.name, ", ".join(_(self.meta.get_label(f)) for f in changed)))

	def on_trash(self):
		if not frappe.flags.ra_cleanup and is_used(self.name):
			frappe.throw(_("{0} is already used and cannot be deleted").format(self.name))
