# AmarVida quotation bridge (Odoo 18)

Public source for a **review-only** website quotation/proforma addon. The addon directory `amarvida_quotation_bridge/` is at the repository root for the CloudPepper custom-addons repository workflow, using branch **18.0**. It has not been installed on the live instance.

The operator reported public version information `server_version=18.0`, `server_serie=18.0`, `protocol_version=1`. Read [ADDON_README.md](ADDON_README.md) for administrator setup, minimum service-account permissions, rollback and synthetic test procedure. [INTEGRATION_CONTRACT.md](INTEGRATION_CONTRACT.md) documents the separate MailCheap adapter and migration still required; [STATUS.md](STATUS.md) records validation and blockers.

Once isolated Odoo 18/PostgreSQL checks and deployment review pass, the established workflow is to add this **public repository** as a CloudPepper custom-addons repository at branch `18.0`, pull/rebuild, refresh the Odoo Apps list and install `amarvida_quotation_bridge` through Apps. Installing on live Odoo requires separate explicit approval; merely adding this source to GitHub does not activate the addon or any mail integration.
