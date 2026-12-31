// Copyright (c) 2026, DUX Digitech. All rights reserved.
frappe.pages["ra-billing"].on_page_load = function (wrapper) {
	frappe.ui.make_app_page({ parent: wrapper, title: __("RA Billing"), single_column: true });
	// the page has its own header
	$(wrapper).find(".page-head").first().hide();
};

frappe.pages["ra-billing"].on_page_show = function (wrapper) {
	const base = "/assets/ra_billing/ra_billing/";
	const host = $(wrapper).find(".layout-main-section")[0] || $(wrapper).find(".page-content")[0];
	frappe.require([base + "tokens.css", base + "app.css", base + "app.js"]).then(() => {
		// the user may have left while the files were loading
		if (window.RABilling && frappe.get_route()[0] === "ra-billing") window.RABilling.mount(host);
	});
};

frappe.pages["ra-billing"].on_page_hide = function () {
	if (window.RABilling) window.RABilling.unmount();
};
