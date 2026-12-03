"""Private, authenticated Odoo RPC endpoint. Never expose this to a website token."""

import base64
import hashlib
import json
import re
import uuid
from decimal import Decimal, ROUND_HALF_UP

from psycopg2 import errorcodes

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


GROUP = "amarvida_quotation_bridge.group_quotation_bridge"
BRIDGE_VERSION = "18.0.1.4.0"
BRIDGE_REPORT = "amarvida_quotation_bridge.action_report_bridge_proforma"
CONSTRAINT = "sale_order_amarvida_external_order_company_uuid_uniq"
EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
NOTE = "Presupuesto pendiente de revisión comercial. Disponibilidad y envío pendientes de confirmar."
PAID_CENTS_PER_BOX = 3 * 1829
PROTECTED = frozenset({"amarvida_external_uuid", "amarvida_request_hash", "amarvida_request_snapshot",
                       "amarvida_commercial_snapshot", "amarvida_customer_notes"})
REQUIRED_FIELDS = {"order_uuid", "company", "contactName", "email", "address", "postalCode", "city", "country", "boxes"}
OPTIONAL_FIELDS = {"phone", "notes"}


class SaleOrder(models.Model):
    _inherit = "sale.order"

    amarvida_external_uuid = fields.Char(copy=False, index=True, readonly=True)
    amarvida_request_hash = fields.Char(copy=False, readonly=True)
    amarvida_request_snapshot = fields.Text(copy=False, readonly=True)
    amarvida_commercial_snapshot = fields.Text(copy=False, readonly=True)
    amarvida_customer_notes = fields.Text(copy=False, readonly=True)

    _sql_constraints = [
        (
            "amarvida_external_order_company_uuid_uniq",
            "unique(company_id, amarvida_external_uuid)",
            "A website request can have only one quotation per company.",
        ),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        if any(PROTECTED.intersection(vals) for vals in vals_list) and not (self.env.su and self.env.user.has_group(GROUP)):
            raise AccessError("Website bridge fields are not writable through generic Sales RPC")
        return super().create(vals_list)

    def write(self, vals):
        if PROTECTED.intersection(vals):
            raise AccessError("Website bridge identity and snapshots are immutable")
        return super().write(vals)

    @api.model
    def _bridge_authorize(self):
        if not self.env.user.has_group(GROUP):
            raise AccessError("Quotation bridge access required")
        if len(self.env.user.company_ids) != 1 or self.env.company != self.env.user.company_id:
            raise AccessError("Bridge account must be restricted to one active company")
        # A service user with ordinary Sales create/write permissions could evade the
        # import endpoint via generic execute_kw calls; fail closed in that case.
        if self.check_access_rights("create", raise_exception=False) or self.check_access_rights("write", raise_exception=False):
            raise AccessError("Bridge account must not have generic Sales write access")

    @api.model
    def _bridge_config(self):
        # Only administrators can change these values; the service account reads them.
        params = self.env["ir.config_parameter"].sudo()
        prefix = "amarvida_quotation_bridge.%s." % self.env.company.id
        try:
            product_id = int(params.get_param(prefix + "product_id") or 0)
            pricelist_id = int(params.get_param(prefix + "pricelist_id") or 0)
            expected_sku = params.get_param(prefix + "product_sku")
        except ValueError as exc:
            raise UserError("Invalid bridge configuration") from exc
        product = self.env["product.product"].sudo().browse(product_id).exists()
        pricelist = self.env["product.pricelist"].sudo().browse(pricelist_id).exists()
        if (
            not product
            or not expected_sku or product.default_code != expected_sku
            or (product.company_id and product.company_id != self.env.company)
            or not product.active
            or not product.sale_ok
            or product.uom_id != self.env.ref("uom.product_uom_unit")
            or not pricelist
            or (pricelist.company_id and pricelist.company_id != self.env.company)
            or not pricelist.active
            or pricelist.currency_id.name != "EUR"
        ):
            raise UserError("Bridge product/pricelist configuration must be reviewed")
        if not self.env["res.lang"].sudo()._lang_get("es_ES"):
            raise UserError("Spanish es_ES language and translations must be installed")
        return product, pricelist

    @api.model
    def bridge_health(self):
        """Authenticated read-only metadata; never return contact or quotation data."""
        self._bridge_authorize()
        product, pricelist = self._bridge_config()
        module = self.env["ir.module.module"].sudo().search([
            ("name", "=", "amarvida_quotation_bridge"), ("state", "=", "installed")], limit=1)
        report = self.env.ref(BRIDGE_REPORT, raise_if_not_found=False)
        if report:
            report = report.sudo()  # scoped metadata read after bridge authorization
        if not module or module.latest_version != BRIDGE_VERSION or not report or report.report_name != "amarvida_quotation_bridge.report_bridge_proforma":
            raise UserError("Bridge installation/version/report is not ready")
        return {"status": "ok", "version": BRIDGE_VERSION, "company_id": self.env.company.id,
                "product_id": product.id, "pricelist_id": pricelist.id, "currency": "EUR"}

    @api.model
    def _bridge_payload(self, payload):
        if not isinstance(payload, dict) or not REQUIRED_FIELDS <= set(payload) or set(payload) - REQUIRED_FIELDS - OPTIONAL_FIELDS:
            raise ValidationError("Unexpected website request fields")
        try:
            order_uuid = str(uuid.UUID(payload["order_uuid"]))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValidationError("Invalid order UUID") from exc
        if order_uuid != payload["order_uuid"]:
            raise ValidationError("Order UUID must be canonical")
        boxes = payload["boxes"]
        if type(boxes) is not int or not 1 <= boxes <= 100:
            raise ValidationError("Invalid box count")
        limits = {"company": 160, "contactName": 120, "email": 254, "phone": 40,
                  "address": 250, "postalCode": 20, "city": 120, "country": 80, "notes": 1000}
        canonical = {"order_uuid": order_uuid, "boxes": boxes}
        for field, limit in limits.items():
            raw = payload.get(field, "")
            if not isinstance(raw, str):
                raise ValidationError("Invalid %s" % field)
            normalized = (raw.replace("\r\n", "\n") if field == "notes" else raw).strip()
            if not normalized and field in REQUIRED_FIELDS:
                raise ValidationError("Missing %s" % field)
            if len(normalized) > limit or any(ord(char) < 32 and not (field == "notes" and char == "\n") for char in normalized):
                raise ValidationError("Invalid %s" % field)
            if field == "email":
                normalized = normalized.lower()
            if field == "country":
                normalized = "ES" if normalized.casefold() in ("es", "españa", "espana") else normalized.upper()
            canonical[field] = normalized
        if not EMAIL.fullmatch(canonical["email"]) or not re.fullmatch(r"[A-Z]{2}", canonical["country"]):
            raise ValidationError("Invalid email or ISO country code")
        digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        return canonical, digest

    @api.model
    def _bridge_country(self, code):
        country = self.env["res.country"].sudo().search([("code", "=", code)], limit=1)
        if not country:
            raise ValidationError("Unknown ISO destination country")
        return country

    @api.model
    def _bridge_existing(self, order_uuid, digest):
        order = self.sudo().search([
            ("company_id", "=", self.env.company.id),
            ("amarvida_external_uuid", "=", order_uuid),
        ], limit=1)
        if order:
            if order.amarvida_request_hash != digest:
                raise ValidationError("Order UUID already used with different request values")
            self._bridge_validate_snapshot(order)
            return order
        return order

    @api.model
    def _bridge_commercial(self, order):
        order = order.sudo()
        def partner_info(partner):
            return {"id": partner.id, "parent": partner.parent_id.id, "name": partner.name,
                    "email": partner.email or "", "phone": partner.phone or "", "vat": partner.vat or "",
                    "street": partner.street or "", "street2": partner.street2 or "",
                    "zip": partner.zip or "", "city": partner.city or "",
                    "state": partner.state_id.id, "country": partner.country_id.id}
        contacts = self.env["res.partner"].sudo().search([
            ("parent_id", "=", order.partner_id.id), ("type", "=", "contact")])
        return {"company": order.company_id.id, "pricelist": order.pricelist_id.id,
                "currency": order.currency_id.id,
                "require_payment": order.require_payment, "require_signature": order.require_signature,
                "buyer": partner_info(order.partner_id),
                "invoice": partner_info(order.partner_invoice_id),
                "delivery": partner_info(order.partner_shipping_id),
                "contacts": [partner_info(p) for p in contacts.sorted("id")],
                "notes": order.amarvida_customer_notes or "", "note": order.note or "",
                "fiscal_position": order.fiscal_position_id.id,
                "untaxed": str(order.amount_untaxed), "tax": str(order.amount_tax), "total": str(order.amount_total),
                "lines": sorted([{"product": line.product_id.id, "sku": line.product_id.default_code,
                                  "product_active": line.product_id.active, "uom": line.product_uom.id,
                                  "product_uom": line.product_id.uom_id.id,
                                  "product_company": line.product_id.company_id.id,
                                  "qty": str(line.product_uom_qty), "unit_price": str(line.price_unit),
                                  "discount": str(line.discount), "subtotal": str(line.price_subtotal),
                                  "taxes": sorted(line.tax_id.ids)} for line in order.order_line],
                                key=lambda line: (line["product"], line["unit_price"], line["qty"]))}

    @api.model
    def _bridge_validate_snapshot(self, order):
        if not order.amarvida_request_snapshot or not order.amarvida_commercial_snapshot:
            raise UserError("Website quotation snapshot missing: manual review required")
        if hashlib.sha256(order.amarvida_request_snapshot.encode()).hexdigest() != order.amarvida_request_hash:
            raise UserError("Website request snapshot changed: manual review required")
        try:
            original = json.loads(order.amarvida_request_snapshot)
            commercial = json.loads(order.amarvida_commercial_snapshot)
        except (ValueError, TypeError) as exc:
            raise UserError("Website quotation snapshot invalid: manual review required") from exc
        if (original.get("order_uuid") != order.amarvida_external_uuid
                or commercial != self._bridge_commercial(order)
                or order.state != "draft"):
            raise UserError("Website quotation modified: manual review required")

    @api.model
    def _bridge_partner(self, values, country):
        # Public email is not identity proof: create a separate review contact.
        # A duplicate import finds the existing quotation before reaching here.
        Partner = self.env["res.partner"].sudo()
        common = {"company_id": self.env.company.id, "country_id": country.id, "lang": "es_ES",
                  "street": values["address"], "zip": values["postalCode"], "city": values["city"]}
        buyer = Partner.create({"name": values["company"] or values["contactName"],
                                "is_company": bool(values["company"]), "email": values["email"],
                                "phone": values["phone"], **common})
        if values["company"]:
            Partner.create({"name": values["contactName"], "type": "contact", "parent_id": buyer.id,
                            "email": values["email"], "phone": values["phone"], "lang": "es_ES",
                            "company_id": self.env.company.id})
        invoice = Partner.create({"name": values["company"] or values["contactName"],
                                  "type": "invoice", "parent_id": buyer.id, **common})
        delivery = Partner.create({"name": values["company"] or values["contactName"],
                                   "type": "delivery", "parent_id": buyer.id, **common})
        return buyer, invoice, delivery

    @api.model
    def _bridge_result(self, order):
        return {
            "order_id": order.id,
            "order_name": order.name,
            "order_uuid": order.amarvida_external_uuid,
            "request_hash": order.amarvida_request_hash,
            "state": order.state,
            "currency": order.currency_id.name,
            "untaxed": str(order.amount_untaxed),
            "tax": str(order.amount_tax),
            "total": str(order.amount_total),
        }

    @api.model
    def bridge_import_quotation(self, payload):
        """One RPC / one transaction; caller must reconcile by UUID after a lost reply."""
        self._bridge_authorize()
        values, digest = self._bridge_payload(payload)
        existing = self._bridge_existing(values["order_uuid"], digest)
        if existing:
            return self._bridge_result(existing)
        product, pricelist = self._bridge_config()
        country = self._bridge_country(values["country"])
        try:
            with self.env.cr.savepoint():
                partner, invoice, delivery = self._bridge_partner(values, country)
                order = self.sudo().with_context(
                    tracking_disable=True, mail_create_nosubscribe=True, mail_create_nolog=True
                ).create({
                    "company_id": self.env.company.id,
                    "partner_id": partner.id,
                    "partner_invoice_id": invoice.id,
                    "partner_shipping_id": delivery.id,
                    "pricelist_id": pricelist.id,
                    "require_signature": False,
                    "require_payment": False,
                    "client_order_ref": values["order_uuid"],
                    "amarvida_external_uuid": values["order_uuid"],
                    "amarvida_request_hash": digest,
                    "amarvida_request_snapshot": json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                    "amarvida_customer_notes": values["notes"],
                    "note": NOTE,
                    "order_line": [
                        (0, 0, {"product_id": product.id, "product_uom_qty": values["boxes"] * 3, "price_unit": 18.29}),
                        (0, 0, {"product_id": product.id, "product_uom_qty": values["boxes"] * 3, "price_unit": 0.0}),
                    ],
                })
                cents = int((Decimal(str(order.amount_untaxed)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                if (order.state != "draft" or order.currency_id.name != "EUR"
                        or cents != values["boxes"] * PAID_CENTS_PER_BOX
                        or order.require_payment or order.require_signature
                        or order.partner_invoice_id != invoice or order.partner_shipping_id != delivery
                        or order.partner_shipping_id.country_id != country
                        or len(order.order_line) != 2
                        or sorted((line.product_id.id, Decimal(str(line.product_uom_qty)),
                                   Decimal(str(line.price_unit)))
                                  for line in order.order_line) != sorted([
                                      (product.id, Decimal(values["boxes"] * 3), Decimal("18.29")),
                                      (product.id, Decimal(values["boxes"] * 3), Decimal("0")),
                                  ])):
                    raise UserError("Quotation did not pass offer validation")
                snapshot = json.dumps(self._bridge_commercial(order), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                # Only this private, authorized import writes the generated snapshot.
                # Generic ORM/RPC write() never accepts these protected fields.
                self.env.cr.execute("UPDATE sale_order SET amarvida_commercial_snapshot = %s WHERE id = %s", (snapshot, order.id))
                order.invalidate_recordset(["amarvida_commercial_snapshot"])
        except Exception as exc:
            if getattr(exc, "pgcode", None) != errorcodes.UNIQUE_VIOLATION or getattr(getattr(exc, "diag", None), "constraint_name", None) != CONSTRAINT:
                raise
            # The conflicting transaction committed while the unique index waited.
            order = self._bridge_existing(values["order_uuid"], digest)
            if not order:
                # Odoo may use a repeatable-read snapshot: after a unique-index
                # conflict the winner is committed but invisible to this RPC.
                # A new RPC transaction can reconcile it; do not re-import.
                return {"reconcile_required": True, "order_uuid": values["order_uuid"], "request_hash": digest}
        return self._bridge_result(order)

    @api.model
    def bridge_reconcile_quotation(self, order_uuid, request_hash):
        self._bridge_authorize()
        if not isinstance(order_uuid, str) or not isinstance(request_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", request_hash):
            raise ValidationError("Invalid reconciliation key")
        try:
            if str(uuid.UUID(order_uuid)) != order_uuid:
                raise ValueError()
        except ValueError as exc:
            raise ValidationError("Invalid order UUID") from exc
        order = self._bridge_existing(order_uuid, request_hash)
        return self._bridge_result(order) if order else False

    @api.model
    def bridge_render_proforma(self, order_uuid, request_hash):
        """Private RPC only: return the native report for the matching quotation."""
        result = self.bridge_reconcile_quotation(order_uuid, request_hash)
        if not result:
            raise UserError("Quotation not found")
        order = self.sudo().browse(result["order_id"])
        if order.state not in ("draft", "sent"):
            raise UserError("Quotation requires manual review")
        self.bridge_health()
        pdf, _ = self.env["ir.actions.report"].sudo()._render_qweb_pdf(BRIDGE_REPORT, res_ids=order.ids)
        if not pdf or not pdf.startswith(b"%PDF"):
            raise UserError("Native proforma rendering failed")
        return {"order_id": order.id, "order_uuid": order_uuid, "request_hash": request_hash,
                "pdf_sha256": hashlib.sha256(pdf).hexdigest(), "pdf_base64": base64.b64encode(pdf).decode("ascii")}
