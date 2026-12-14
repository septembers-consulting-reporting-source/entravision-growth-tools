# Entravision growth tools

Source handoff from September Reporting, prepared December 14, 2026 for Entravision engineering.

This repository contains the estimate builder, campaign management, estimate to campaign launch, API optimization, and connectors requested by Christopher Hill. It is an integration kit for Entravision's application. It is not a separately deployed service. The original production repository and its history are not included.

## Start here

| Capability | Main code | What is included |
|---|---|---|
| Estimate builder | [Estimate package](portal/lms_estimate/), [screen adapter](portal/lms_host.py) | Category libraries in English and Spanish, keywords, negatives, ad variants, geography, forecasts, saved versions, approval, printable estimates |
| Campaign management | [Manage reads](portal/manage_campaign.py), [actions](portal/manage_actions.py), [build package](portal/campaign_management/build/) | Campaign and ad group drilldowns, keywords, search terms, assets, audiences, negative lists, campaign builds and write adapters |
| Estimate to campaign launch | [Send flow](portal/lms_send.py), [Google writer](portal/lms_google_send.py), [build sends](portal/campaign_management/build/build_sends.py) | Approved estimate to campaign operations, validation, guarded send, receipts, readback and recovery for uncertain responses |
| API optimization | [Engine](portal/optimization_engine.py), [endpoints](portal/optimization_api.py), [provider](portal/optimization_provider.py), [negative safeguards](portal/optimization_negatives.py) | Account context, search term analysis, congruence analysis, proposed changes, review and application safeguards, model provider configuration |
| Connectors | [Connector guide](CONNECTORS.md), [source adapters](src/), [custom connector UI](portal/custom_connectors.py) | Google Ads, Meta, GA4, Microsoft Ads, TikTok, Shopify, CallRail and custom data connectors |

Shared modules and frontend assets are included because these features use the same storage, account, authorization and write contracts. Their presence does not mean that every September Reporting feature has been packaged as a separate product.

1. Read [INTEGRATION.md](INTEGRATION.md) for the host contracts and configuration.
2. Read [CONNECTORS.md](CONNECTORS.md) for account and service prerequisites.
3. Read [VERIFICATION.md](VERIFICATION.md) for checks and limits.
4. Use [SOURCE_MANIFEST.json](SOURCE_MANIFEST.json) to trace each included file to the source revision and its SHA256. Generic examples replace customer references in the files marked there.

The estimate package's detailed [HANDOFF.md](portal/lms_estimate/HANDOFF.md) is included as technical reference. Its historical validation claims are not fresh validation of this handoff; VERIFICATION.md records this handoff's actual checks.

No license grant or ownership transfer is added by this packaging. Third party fonts and Turbo retain their included notices.
