# Copyright (c) 2026, DUX Digitech. All rights reserved.
import frappe
from frappe import _
from frappe.model.document import Document

from ra_billing import masters


class RAProvisionalSum(Document):
	def autoname(self):
		self.name = f"{masters.code_of(self.town)}-PS-{self.serial_no}"

	def validate(self):
		if float(self.provision or 0) <= 0:
			frappe.throw(_("The provision must be above zero"))
		old = self.get_doc_before_save()
		if old and (old.town != self.town or old.serial_no != self.serial_no):
			frappe.throw(_("The town and number of a provisional sum cannot change"))
		if old and float(old.provision) != float(self.provision) and self.claimed():
			frappe.throw(_("This provisional sum is already claimed in a bill. Its amount cannot change"))

	def claimed(self):
		return frappe.db.exists("RA Bill Provisional", {"provisional_sum": self.name})

	def on_trash(self):
		if not frappe.flags.ra_cleanup and self.claimed():
			frappe.throw(_("This provisional sum is already claimed in a bill and cannot be deleted"))
