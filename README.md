# AmarVida quotation bridge (Odoo 18)

Public source for a **review-only** website quotation/proforma addon and independent Spanish order-page/worker. The addon directory `amarvida_quotation_bridge/` is at the repository root for the CloudPepper custom-addons repository workflow, using source branch **18.0**. `order-web/` is a separate app (not a MailCheap deployment); it writes only approved account-scoped order collections. Operator-reported production state, distinct from synthetic CI, is recorded in `STATUS.md`.

The operator reported public version information `server_version=18.0`, `server_serie=18.0`, `protocol_version=1`. Read [ADDON_README.md](ADDON_README.md) for the Spanish-only candidate addon upgrade, [INTEGRATION_CONTRACT.md](INTEGRATION_CONTRACT.md) for the order service and runtime permissions, [APP_SCOPED_HANDOVER.md](APP_SCOPED_HANDOVER.md) for app-only health/migration/release gates, and [gateway/INSTALL_REVIEW.md](gateway/INSTALL_REVIEW.md) for **uninstalled** forced-command gateway source. [STATUS.md](STATUS.md) records exact validation and blockers.

The operator reports the addon installed at prior version `18.0.1.3.0`. Installing/upgrading candidate `18.0.1.4.0` and activating automatic processing require a separate explicit operator-approved CloudPepper action; a GitHub push alone neither upgrades live Odoo nor sends mail.
