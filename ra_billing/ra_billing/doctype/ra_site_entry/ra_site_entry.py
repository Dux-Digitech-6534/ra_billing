# Copyright (c) 2026, DUX Digitech. All rights reserved.
from ra_billing.guard import SiteRow, stop


class RASiteEntry(SiteRow):
	def check_values(self):
		from ra_billing.rows import clean_entry

		values, errors, _warnings = clean_entry(self.as_dict())
		if errors:
			stop(errors)
		self.update(values)
