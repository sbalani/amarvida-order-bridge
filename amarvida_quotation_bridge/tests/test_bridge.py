import uuid
from decimal import Decimal

from psycopg2 import IntegrityError

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestQuotationBridge(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not cls.env["res.lang"]._lang_get("es_ES"):
            raise AssertionError("Synthetic Odoo must install es_ES translations")
        cls.company = cls.env.company
        eur = cls.env.ref("base.EUR")
        cls.company.currency_id = eur
        cls.product = cls.env["product.product"].create({
            "name": "Synthetic mango", "default_code": "MAN-04", "sale_ok": True,
            "list_price": 999.0, "taxes_id": [(5, 0, 0)],
            "uom_id": cls.env.ref("uom.product_uom_unit").id,
        })
        cls.pricelist = cls.env["product.pricelist"].create({"name": "Synthetic EUR", "currency_id": eur.id})
        prefix = "amarvida_quotation_bridge.%s." % cls.company.id
        params = cls.env["ir.config_parameter"].sudo()
        params.set_param(prefix + "product_id", str(cls.product.id))
        params.set_param(prefix + "pricelist_id", str(cls.pricelist.id))
        params.set_param(prefix + "product_sku", cls.product.default_code)
        group = cls.env.ref("amarvida_quotation_bridge.group_quotation_bridge")
        cls.bridge_user = cls.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Synthetic bridge", "login": "bridge-test-%s" % uuid.uuid4(),
            "company_id": cls.company.id, "company_ids": [(6, 0, [cls.company.id])],
            "groups_id": [(6, 0, [cls.env.ref("base.group_portal").id, group.id])],
        })

    def payload(self, **changes):
        request = {"order_uuid": str(uuid.uuid4()), "company": "Synthetic buyer SL", "contactName": "Synthetic Buyer",
                   "email": "synthetic@example.invalid", "phone": "+34910000000", "address": "Calle Sintética 1",
                   "postalCode": "28001", "city": "Madrid", "country": "España", "notes": "Entrega a revisar", "boxes": 1}
        request.update(changes)
        return request

    def bridge(self):
        return self.env["sale.order"].with_user(self.bridge_user).with_company(self.company)

    def test_offer_draft_address_tax_and_idempotency(self):
        self.assertTrue(self.bridge_user.has_group("base.group_portal"))
        self.assertFalse(self.bridge_user.has_group("base.group_user"))
        self.assertFalse(self.bridge().check_access_rights("create", raise_exception=False))
        request = self.payload(boxes=2)
        first = self.bridge().bridge_import_quotation(request)
        self.assertEqual(self.bridge().bridge_import_quotation(request), first)
        order = self.env["sale.order"].browse(first["order_id"])
        self.assertEqual((order.state, order.currency_id.name), ("draft", "EUR"))
        self.assertEqual(sorted((l.product_id.id, l.product_uom_qty, l.price_unit) for l in order.order_line),
                         [(self.product.id, 6, 0.0), (self.product.id, 6, 18.29)])
        self.assertEqual(round(order.amount_untaxed * 100), 10974)
        self.assertEqual(self.product.list_price, 999.0)
        self.assertFalse(order.invoice_ids)
        self.assertFalse(order.require_signature or order.require_payment)
        self.assertEqual(order.partner_shipping_id.street, "Calle Sintética 1")
        self.assertEqual(order.partner_invoice_id.zip, "28001")
        self.assertEqual(order.partner_shipping_id.country_id.code, "ES")
        self.assertEqual(order.partner_id.name, "Synthetic buyer SL")
        self.assertEqual(order.partner_id.lang, "es_ES")
        self.assertEqual(order.partner_invoice_id.lang, "es_ES")
        self.assertEqual(order.partner_shipping_id.lang, "es_ES")
        self.assertTrue(all(p.lang == "es_ES" for p in order.partner_id.child_ids))
        self.assertEqual(order.amarvida_customer_notes, "Entrega a revisar")
        self.assertEqual(order.fiscal_position_id, self.env["account.fiscal.position"]._get_fiscal_position(order.partner_id, order.partner_shipping_id))
        self.assertEqual(self.bridge().bridge_reconcile_quotation(request["order_uuid"], first["request_hash"]), first)

    def test_box_bounds_and_integer_cents(self):
        for boxes in (1, 3, 7, 100):
            result = self.bridge().bridge_import_quotation(self.payload(boxes=boxes))
            order = self.env["sale.order"].browse(result["order_id"])
            self.assertEqual(round(order.amount_untaxed * 100), boxes * 5487)
            self.assertEqual(sorted((l.product_uom_qty, l.price_unit) for l in order.order_line),
                             [(boxes * 3, 0), (boxes * 3, 18.29)])
        for boxes in (0, 101, True, 1.5):
            with self.assertRaises(ValidationError):
                self.bridge().bridge_import_quotation(self.payload(boxes=boxes))

    def test_notes_newline_normalization_and_other_controls_rejected(self):
        request = self.payload(notes="Primera\r\nSegunda")
        response = self.bridge().bridge_import_quotation(request)
        self.assertEqual(self.env["sale.order"].browse(response["order_id"]).amarvida_customer_notes, "Primera\nSegunda")
        self.assertEqual(self.bridge().bridge_import_quotation(dict(request, notes="Primera\nSegunda")), response)
        with self.assertRaises(ValidationError):
            self.bridge().bridge_import_quotation(self.payload(address="Calle\nOtra"))

    def test_configuration_rejects_inactive_unit_company_and_currency(self):
        self.product.active = False
        with self.assertRaises(UserError):
            self.bridge().bridge_import_quotation(self.payload())
        self.product.active = True
        self.pricelist.active = False
        with self.assertRaises(UserError):
            self.bridge().bridge_import_quotation(self.payload())
        self.pricelist.active = True
        self.pricelist.currency_id = self.env.ref("base.USD")
        with self.assertRaises(UserError):
            self.bridge().bridge_import_quotation(self.payload())
        self.pricelist.currency_id = self.env.ref("base.EUR")
        wrong_unit = self.env["product.product"].create({
            "name": "Synthetic wrong unit", "default_code": "MAN-04", "sale_ok": True,
            "uom_id": self.env.ref("uom.product_uom_kgm").id,
        })
        key = "amarvida_quotation_bridge.%s.product_id" % self.company.id
        self.env["ir.config_parameter"].sudo().set_param(key, str(wrong_unit.id))
        with self.assertRaises(UserError):
            self.bridge().bridge_import_quotation(self.payload())
        wrong_unit.company_id = self.env["res.company"].create({"name": "Synthetic other"})
        with self.assertRaises(UserError):
            self.bridge().bridge_import_quotation(self.payload())

    def test_tampering_missing_address_and_uuid_collision(self):
        request = self.payload()
        for extra in ({"price": 0}, {"company_id": self.company.id}, {"state": "sale"}):
            with self.assertRaises(ValidationError):
                self.bridge().bridge_import_quotation(dict(request, **extra))
        for change in ({"country": "XX"}, {"address": ""}, {"email": "invalid"}):
            with self.assertRaises(ValidationError):
                self.bridge().bridge_import_quotation(dict(request, **change))
        first = self.bridge().bridge_import_quotation(request)
        with self.assertRaises(ValidationError):
            self.bridge().bridge_import_quotation(dict(request, address="Other street"))
        with self.assertRaises(ValidationError):
            self.bridge().bridge_reconcile_quotation(request["order_uuid"], "0" * 64)
        self.assertEqual(first["state"], "draft")

    def test_postgres_unique_constraint(self):
        request = self.payload()
        result = self.bridge().bridge_import_quotation(request)
        original = self.env["sale.order"].browse(result["order_id"])
        unrelated = self.env["sale.order"].sudo().create({"partner_id": original.partner_id.id,
            "company_id": self.company.id, "pricelist_id": self.pricelist.id})
        with self.assertRaises(IntegrityError):
            with self.env.cr.savepoint():
                self.env.cr.execute("UPDATE sale_order SET amarvida_external_uuid = %s WHERE id = %s",
                                    (request["order_uuid"], unrelated.id))
        self.assertEqual(self.env["sale.order"].search_count([("amarvida_external_uuid", "=", request["order_uuid"])]), 1)

    def test_existing_quote_tamper_blocks_reconcile_and_pdf(self):
        request = self.payload()
        response = self.bridge().bridge_import_quotation(request)
        order = self.env["sale.order"].browse(response["order_id"])
        with self.assertRaises(AccessError):
            order.write({"amarvida_request_hash": "0" * 64})
        with self.assertRaises(AccessError):
            order.write({"amarvida_commercial_snapshot": "{}"})
        alternate = self.env["product.product"].create({"name": "Synthetic other product", "sale_ok": True})
        free_line = order.order_line.filtered(lambda line: line.price_unit == 0)
        free_line.write({"product_id": alternate.id, "price_unit": 0})
        self.assertEqual(round(order.amount_untaxed * 100), 5487)
        with self.assertRaises(UserError):
            self.bridge().bridge_reconcile_quotation(request["order_uuid"], response["request_hash"])
        with self.assertRaises(UserError):
            self.bridge().bridge_render_proforma(request["order_uuid"], response["request_hash"])
        address_request = self.payload()
        address_quote = self.bridge().bridge_import_quotation(address_request)
        address_order = self.env["sale.order"].browse(address_quote["order_id"])
        address_order.partner_shipping_id.street = "Calle Manipulada 9"
        self.assertEqual(round(address_order.amount_untaxed * 100), 5487)
        with self.assertRaises(UserError):
            self.bridge().bridge_reconcile_quotation(address_request["order_uuid"], address_quote["request_hash"])

    def test_address_and_portal_flag_edits_refuse_reconcile_and_pdf(self):
        state = self.env["res.country.state"].create({"name": "Synthetic Province", "code": "ZZ",
            "country_id": self.env["res.country"].search([("code", "=", "ES")], limit=1).id})
        for field, update in (
            ("street2", lambda order: order.partner_shipping_id.write({"street2": "Piso 2"})),
            ("state_id", lambda order: order.partner_invoice_id.write({"state_id": state.id})),
            ("require_payment", lambda order: order.write({"require_payment": True})),
            ("require_signature", lambda order: order.write({"require_signature": True})),
        ):
            with self.subTest(field=field):
                request = self.payload()
                response = self.bridge().bridge_import_quotation(request)
                order = self.env["sale.order"].browse(response["order_id"])
                update(order)
                self.assertEqual(round(order.amount_untaxed * 100), 5487)
                with self.assertRaises(UserError):
                    self.bridge().bridge_reconcile_quotation(request["order_uuid"], response["request_hash"])
                with self.assertRaises(UserError):
                    self.bridge().bridge_render_proforma(request["order_uuid"], response["request_hash"])

    def test_existing_contact_is_not_overwritten(self):
        partner = self.env["res.partner"].create({"name": "Original", "email": "synthetic@example.invalid"})
        result = self.bridge().bridge_import_quotation(self.payload(contactName="Untrusted Name"))
        self.assertNotEqual(self.env["sale.order"].browse(result["order_id"]).partner_id, partner)
        self.assertEqual(partner.name, "Original")

    def test_unprivileged_account_denied(self):
        outsider = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Synthetic outsider", "login": "outsider-%s" % uuid.uuid4(),
            "groups_id": [(6, 0, [self.env.ref("base.group_user").id])],
        })
        with self.assertRaises(AccessError):
            self.env["sale.order"].with_user(outsider).bridge_import_quotation(self.payload())
        with self.assertRaises(AccessError):
            self.env["sale.order"].with_user(outsider).bridge_health()

    def test_bridge_health_is_read_only_metadata_and_fails_closed(self):
        result = self.bridge().bridge_health()
        self.assertEqual(result, {"status": "ok", "version": "18.0.1.4.0",
            "company_id": self.company.id, "product_id": self.product.id,
            "pricelist_id": self.pricelist.id, "currency": "EUR"})
        self.pricelist.active = False
        with self.assertRaises(UserError):
            self.bridge().bridge_health()

    def test_portal_bridge_denied_generic_unrelated_models(self):
        sale = self.env["sale.order"].with_user(self.bridge_user)
        self.assertFalse(sale.check_access_rights("create", raise_exception=False))
        self.assertFalse(sale.check_access_rights("write", raise_exception=False))
        unrelated_partner = self.env["res.partner"].create({"name": "Synthetic unrelated customer"})
        unrelated_order = self.env["sale.order"].create({"partner_id": unrelated_partner.id})
        other_company = self.env["res.company"].create({"name": "Synthetic unrelated company"})
        sales_journal = self.env["account.journal"].create({"name": "Synthetic sales journal",
            "code": "SYN", "type": "sale", "company_id": self.company.id})
        unrelated_invoice = self.env["account.move"].create({"move_type": "out_invoice",
            "partner_id": unrelated_partner.id, "journal_id": sales_journal.id})
        for record in (unrelated_partner, unrelated_order, other_company, unrelated_invoice):
            with self.subTest(model=record._name):
                with self.assertRaises(AccessError):
                    record.with_user(self.bridge_user).read(["name"])
        if "stock.move" in self.env.registry.models:
            self.assertFalse(self.env["stock.move"].with_user(self.bridge_user).check_access_rights("read", raise_exception=False))

    def test_service_only_group_without_internal_or_portal_can_import(self):
        group = self.env.ref("amarvida_quotation_bridge.group_quotation_bridge")
        restricted = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Synthetic bridge only", "login": "bridge-only-%s" % uuid.uuid4(),
            "company_id": self.company.id, "company_ids": [(6, 0, [self.company.id])],
            "groups_id": [(6, 0, [group.id])],
        })
        self.assertTrue(restricted.has_group("amarvida_quotation_bridge.group_quotation_bridge"))
        self.assertFalse(restricted.has_group("base.group_user"))
        self.assertFalse(restricted.has_group("base.group_portal"))
        scoped = self.env["sale.order"].with_user(restricted).with_company(self.company)
        self.assertFalse(scoped.check_access_rights("create", raise_exception=False))
        self.assertFalse(scoped.check_access_rights("write", raise_exception=False))
        request = self.payload()
        response = scoped.bridge_import_quotation(request)
        self.assertEqual(scoped.bridge_reconcile_quotation(request["order_uuid"], response["request_hash"]), response)
        unrelated = self.env["res.partner"].create({"name": "Synthetic unrelated partner"})
        order = self.env["sale.order"].create({"partner_id": unrelated.id})
        company = self.env["res.company"].create({"name": "Synthetic unrelated company"})
        journal = self.env["account.journal"].create({"name": "Synthetic only-group journal",
            "code": "SGR", "type": "sale", "company_id": self.company.id})
        invoice = self.env["account.move"].create({"move_type": "out_invoice",
            "partner_id": unrelated.id, "journal_id": journal.id})
        for record in (unrelated, order, company, invoice):
            with self.subTest(model=record._name):
                with self.assertRaises(AccessError):
                    record.with_user(restricted).read(["name"])
        if "stock.move" in self.env.registry.models:
            self.assertFalse(self.env["stock.move"].with_user(restricted).check_access_rights("read", raise_exception=False))

    def test_company_boundary(self):
        other = self.env["res.company"].create({"name": "Synthetic unrelated company"})
        with self.assertRaises(AccessError):
            self.env["sale.order"].with_user(self.bridge_user).with_company(other).bridge_import_quotation(self.payload())

    def test_native_spanish_proforma_html(self):
        request = self.payload()
        response = self.bridge().bridge_import_quotation(request)
        quote = self.env["sale.order"].browse(response["order_id"])
        quote.partner_id.lang = "en_US"  # Existing approved quote may have English customer language.
        html, _ = self.env["ir.actions.report"]._render_qweb_html(
            "amarvida_quotation_bridge.action_report_bridge_proforma", [response["order_id"]])
        text = html.decode() if isinstance(html, bytes) else html
        self.assertIn("Presupuesto pendiente de revisión comercial", text)
        self.assertIn(response["order_name"], text)
        self.assertNotIn("Pro-Forma Invoice", text)
        self.assertNotIn("Issued Date", text)
        with self.assertRaises(ValidationError):
            self.bridge().bridge_render_proforma(request["order_uuid"], "0" * 64)
