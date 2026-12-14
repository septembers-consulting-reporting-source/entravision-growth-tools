# Connectors

Connector implementations are included. Connections themselves, account access and credentials are not transferred. Register OAuth callback routes in Entravision's host and provider consoles, use Entravision's secret storage, and explicitly scope each connection to the correct tenant and account.

| Connector | Included implementation | Entravision supplies |
|---|---|---|
| Google Ads | `src/auth.py`, `src/accounts.py`, `src/extract.py`, `portal/lms_google.py`, `portal/lms_google_send.py`, `src/write/` | Developer token, OAuth client and consent, refresh token, manager/customer IDs and approved scopes |
| GA4 | `src/auth.py`, `src/extract.py`, shared account/store adapters | Property IDs, authorized OAuth identity or service account access |
| Meta Ads | `src/auth.py`, `src/extract.py`, `portal/meta_manage*`, `portal/meta_create*`, `src/write/meta_assets.py` | Meta app configuration, access tokens, business/ad account permissions and callback wiring |
| Microsoft Ads | `portal/msads_connect.py`, `src/msads_api.py`, `src/write/msads_manage.py` | Microsoft app registration, OAuth callback, developer token and customer/account scope |
| TikTok | `portal/tiktok_connect.py`, `src/tiktok_api.py` | App authorization, advertiser scope and access credentials |
| Shopify | `portal/shopify_connect.py` | Shopify app configuration, store authorization and callback/webhook wiring required by the adapter |
| CallRail | `portal/callrail_connect.py`, `src/callrail_api.py` | CallRail credentials and authorized company/account scope |
| Custom data | `src/custom_connector.py`, `src/custom_connector_source.py`, `src/custom_connector_suggest.py`, `src/custom_connector_bq.py`, `portal/custom_connectors.py` | Source mapping, approved source access, tenant scope and BigQuery resources |
| Shared infrastructure | `src/config.py`, `src/store.py`, `src/load_bq.py`, `portal/oauth_exchange.py`, `portal/cred_pin.py`, `portal/connections_landing.py` | Firestore, BigQuery, Secret Manager and optional storage bucket in Entravision's project |

A connector in this table does not imply campaign writes are supported on every platform. Read, forecast, create and manage capabilities differ by adapter. Review the selected operation in code before enabling it. Google and Meta sign in entry routes from the original application are not bundled as a runnable host; Entravision must provide those routes and their authorization checks.
