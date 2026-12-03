import uuid
from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestQuotationBridge(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        eur = cls.env.ref("base.EUR")
        cls.company.currency_id = eur
        cls.product = cls.env["product.product"].create({
            "name": "Synthetic mango", "default_code": "MAN-04", "sale_ok": True,
            "list_price": 999.0, "taxes_id": [(5, 0, 0)],
        })
        cls.pricelist = cls.env["product.pricelist"].create({"name": "Synthetic EUR", "currency_id": eur.id})
        prefix = "amarvida_quotation_bridge.%s." % cls.company.id
        params = cls.env["ir.config_parameter"].sudo()
        params.set_param(prefix + "product_id", str(cls.product.id))
        params.set_param(prefix + "pricelist_id", str(cls.pricelist.id))
        group = cls.env.ref("amarvida_quotation_bridge.group_quotation_bridge")
        cls.bridge_user = cls.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Synthetic bridge", "login": "bridge-test-%s" % uuid.uuid4(),
            "company_id": cls.company.id, "company_ids": [(6, 0, [cls.company.id])],
            "groups_id": [(6, 0, [cls.env.ref("base.group_user").id, group.id])],
        })

    def payload(self, **changes):
        request = {"order_uuid": str(uuid.uuid4()), "name": "Synthetic Buyer", "email": "synthetic@example.invalid", "boxes": 1}
        request.update(changes)
        return request

    def bridge(self):
        return self.env["sale.order"].with_user(self.bridge_user).with_company(self.company)

    def test_offer_is_draft_and_idempotent(self):
        self.assertFalse(self.bridge().check_access_rights("create", raise_exception=False))
        request = self.payload(boxes=2)
        first = self.bridge().bridge_import_quotation(request)
        second = self.bridge().bridge_import_quotation(request)
        self.assertEqual(first, second)
        order = self.env["sale.order"].browse(first["order_id"])
        self.assertEqual(order.state, "draft")
        self.assertEqual(order.currency_id.name, "EUR")
        self.assertEqual(len(order.order_line), 2)
        self.assertEqual([(line.product_id, line.product_uom_qty, line.price_unit) for line in order.order_line], [
            (self.product, 6, 18.29), (self.product, 6, 0.0),
        ])
        self.assertEqual(order.amount_untaxed, 109.74)
        self.assertEqual(self.product.list_price, 999.0)
        self.assertFalse(order.invoice_ids)
        self.assertEqual(self.bridge().bridge_reconcile_quotation(request["order_uuid"], first["request_hash"]), first)

    def test_tampering_and_uuid_collision(self):
        request = self.payload()
        for extra in ({"price": 0}, {"company_id": self.company.id}, {"state": "sale"}):
            with self.assertRaises(ValidationError):
                self.bridge().bridge_import_quotation(dict(request, **extra))
        first = self.bridge().bridge_import_quotation(request)
        with self.assertRaises(ValidationError):
            self.bridge().bridge_import_quotation(dict(request, boxes=2))
        with self.assertRaises(ValidationError):
            self.bridge().bridge_reconcile_quotation(request["order_uuid"], "0" * 64)
        self.assertEqual(first["state"], "draft")

    def test_existing_contact_is_not_overwritten(self):
        partner = self.env["res.partner"].create({"name": "Original", "email": "synthetic@example.invalid"})
        response = self.bridge().bridge_import_quotation(self.payload(name="Untrusted Name"))
        self.assertNotEqual(self.env["sale.order"].browse(response["order_id"]).partner_id, partner)
        self.assertEqual(partner.name, "Original")

    def test_unprivileged_account_denied(self):
        outsider = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Synthetic outsider", "login": "outsider-%s" % uuid.uuid4(),
            "groups_id": [(6, 0, [self.env.ref("base.group_user").id])],
        })
        with self.assertRaises(AccessError):
            self.env["sale.order"].with_user(outsider).bridge_import_quotation(self.payload())

    def test_company_boundary(self):
        other = self.env["res.company"].create({"name": "Synthetic other company"})
        with self.assertRaises(AccessError):
            self.env["sale.order"].with_user(self.bridge_user).with_company(other).bridge_import_quotation(self.payload())

    def test_native_report_bound_to_quote(self):
        request = self.payload()
        response = self.bridge().bridge_import_quotation(request)
        # Render the actual Odoo 18 QWeb template. In Odoo test mode PDF
        # rendering falls back to HTML; the PDF RPC gate is checked separately.
        html, _ = self.env["ir.actions.report"]._render_qweb_html("sale.action_report_pro_forma_invoice", res_ids=[response["order_id"]])
        self.assertIn("Website quotation pending manual review", html.decode() if isinstance(html, bytes) else html)
        self.assertIn("Pro-Forma Invoice", html.decode() if isinstance(html, bytes) else html)
        with patch.object(type(self.env["ir.actions.report"]), "_render_qweb_pdf", return_value=(b"%PDF synthetic", "pdf")) as render:
            report = self.bridge().bridge_render_proforma(request["order_uuid"], response["request_hash"])
            render.assert_called_once()
            self.assertEqual(render.call_args.args[0], "sale.action_report_pro_forma_invoice")
            self.assertEqual(render.call_args.kwargs["res_ids"], [response["order_id"]])
        self.assertEqual(report["order_id"], response["order_id"])
        self.assertTrue(report["pdf_base64"].startswith("JVBER"))
        with self.assertRaises(ValidationError):
            self.bridge().bridge_render_proforma(request["order_uuid"], "0" * 64)
