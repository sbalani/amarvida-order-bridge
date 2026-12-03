"""Private, authenticated Odoo RPC endpoint. Never expose this to a website token."""

import base64
import hashlib
import json
import re
import uuid

from psycopg2 import errorcodes

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


GROUP = "amarvida_quotation_bridge.group_quotation_bridge"
CONSTRAINT = "sale_order_amarvida_external_order_company_uuid_uniq"
EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
NOTE = "Website request: quotation pending manual review. Shipping and availability pending."


class SaleOrder(models.Model):
    _inherit = "sale.order"

    amarvida_external_uuid = fields.Char(copy=False, index=True, readonly=True)
    amarvida_request_hash = fields.Char(copy=False, readonly=True)

    _sql_constraints = [
        (
            "amarvida_external_order_company_uuid_uniq",
            "unique(company_id, amarvida_external_uuid)",
            "A website request can have only one quotation per company.",
        ),
    ]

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
        except ValueError as exc:
            raise UserError("Invalid bridge configuration") from exc
        product = self.env["product.product"].sudo().browse(product_id).exists()
        pricelist = self.env["product.pricelist"].sudo().browse(pricelist_id).exists()
        if (
            not product
            or product.default_code != "MAN-04"
            or (product.company_id and product.company_id != self.env.company)
            or not product.sale_ok
            or not pricelist
            or (pricelist.company_id and pricelist.company_id != self.env.company)
            or pricelist.currency_id.name != "EUR"
        ):
            raise UserError("Bridge product/pricelist configuration must be reviewed")
        return product, pricelist

    @api.model
    def _bridge_payload(self, payload):
        if not isinstance(payload, dict) or set(payload) != {"order_uuid", "name", "email", "boxes"}:
            raise ValidationError("Unexpected website request fields")
        try:
            order_uuid = str(uuid.UUID(payload["order_uuid"]))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValidationError("Invalid order UUID") from exc
        if order_uuid != payload["order_uuid"]:
            raise ValidationError("Order UUID must be canonical")
        name, email, boxes = payload["name"], payload["email"], payload["boxes"]
        if not isinstance(name, str) or not isinstance(email, str) or type(boxes) is not int:
            raise ValidationError("Invalid customer or quantity")
        name, email = name.strip(), email.strip().lower()
        if not 1 <= len(name) <= 120 or any(ord(char) < 32 for char in name):
            raise ValidationError("Invalid customer name")
        if len(email) > 254 or not EMAIL.fullmatch(email) or not 1 <= boxes <= 2:
            raise ValidationError("Invalid email or box count")
        canonical = {"order_uuid": order_uuid, "name": name, "email": email, "boxes": boxes}
        digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        return canonical, digest

    @api.model
    def _bridge_existing(self, order_uuid, digest):
        order = self.sudo().search([
            ("company_id", "=", self.env.company.id),
            ("amarvida_external_uuid", "=", order_uuid),
        ], limit=1)
        if order:
            if order.amarvida_request_hash != digest:
                raise ValidationError("Order UUID already used with different request values")
            return order
        return order

    @api.model
    def _bridge_partner(self, name, email):
        # Public email is not identity proof: create a separate review contact.
        # A duplicate import finds the existing quotation before reaching here.
        return self.env["res.partner"].sudo().create({"name": name, "email": email, "company_id": self.env.company.id})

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
        try:
            with self.env.cr.savepoint():
                partner = self._bridge_partner(values["name"], values["email"])
                order = self.sudo().with_context(
                    tracking_disable=True, mail_create_nosubscribe=True, mail_create_nolog=True
                ).create({
                    "company_id": self.env.company.id,
                    "partner_id": partner.id,
                    "pricelist_id": pricelist.id,
                    "client_order_ref": values["order_uuid"],
                    "amarvida_external_uuid": values["order_uuid"],
                    "amarvida_request_hash": digest,
                    "note": NOTE,
                    "order_line": [
                        (0, 0, {"product_id": product.id, "product_uom_qty": values["boxes"] * 3, "price_unit": 18.29}),
                        (0, 0, {"product_id": product.id, "product_uom_qty": values["boxes"] * 3, "price_unit": 0.0}),
                    ],
                })
                if order.state != "draft" or order.currency_id.name != "EUR" or round(order.amount_untaxed, 2) != values["boxes"] * 54.87:
                    raise UserError("Quotation did not pass offer validation")
        except Exception as exc:
            if getattr(exc, "pgcode", None) != errorcodes.UNIQUE_VIOLATION or getattr(getattr(exc, "diag", None), "constraint_name", None) != CONSTRAINT:
                raise
            # The conflicting transaction committed while the unique index waited.
            order = self._bridge_existing(values["order_uuid"], digest)
            if not order:
                raise UserError("Concurrent quotation not yet visible; reconcile before retry") from exc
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
        pdf, _ = self.env["ir.actions.report"].sudo()._render_qweb_pdf("sale.action_report_pro_forma_invoice", res_ids=order.ids)
        if not pdf or not pdf.startswith(b"%PDF"):
            raise UserError("Native proforma rendering failed")
        return {"order_id": order.id, "order_uuid": order_uuid, "request_hash": request_hash,
                "pdf_sha256": hashlib.sha256(pdf).hexdigest(), "pdf_base64": base64.b64encode(pdf).decode("ascii")}
