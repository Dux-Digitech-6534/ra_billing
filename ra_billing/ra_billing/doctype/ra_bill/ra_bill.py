# Copyright (c) 2026, DUX Digitech. All rights reserved.
import frappe
from frappe import _
from frappe.model.document import Document

from ra_billing import masters
from ra_billing.guard import LOCKED_BILL, is_internal, refuse


class RABill(Document):
	def autoname(self):
		self.name = f"RA-{masters.code_of(self.town)}-{int(self.ra_no):02d}"

	def validate(self):
		# Amounts, holds and history of a bill come from the engine only. A draft made in Desk would skip it.
		if not is_internal():
			refuse(_("RA bills are created and changed only on the RA Billing page"))
		old = self.get_doc_before_save()
		if old and old.status in LOCKED_BILL and not (old.status == "PIU Approved" and self.status == "Paid"):
			refuse(_("{0} is locked").format(self.name))
		if old and (old.town != self.town or old.ra_no != self.ra_no):
			refuse(_("The town and number of a bill cannot change"))

	def on_trash(self):
		if self.status in LOCKED_BILL and not frappe.flags.ra_cleanup and frappe.flags.ra_opening != self.name:
			refuse(_("{0} is locked and cannot be deleted").format(self.name))
		if not is_internal():
			refuse(_("Delete a draft bill on the RA Billing page"))


def on_doctype_update():
	frappe.db.add_unique("RA Bill", ["town", "ra_no"], constraint_name="unique_town_ra_no")
