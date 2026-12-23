# Shopify Admin API connection

Use your own app and store. **A Storefront API token is not an Admin API token.**
Never embed credentials in a script or ask customers to supply them.

## Recommended: your app, your organization's store

1. Create an app in Shopify's Dev Dashboard and install it on the target store.
   Start with `read_orders`, `read_products` and `read_customers` for support
   context. Check protected customer data access for names, email and addresses.
2. In `config/support.local.json`, set `shopify.mode` to `api`, `shopify.shop` to
   the exact `store.myshopify.com` hostname, and pin a supported stable Admin API
   version. The example pins `2026-10`; review Shopify's version schedule before
   future deployments rather than silently using `unstable`.
3. For apps/stores eligible for the same-organization client credentials grant,
   copy the **schema** in `config/shopify-credentials.example.json` to
   `.secrets/shopify.json` and fill in your own app's client ID and secret using a
   private editor/secret manager. Set its `shop` to the same hostname as config.
   The client exchanges these for an expiring token and stores it privately.
4. Alternatively, supply a legitimately obtained Admin API token through your
   secret manager as `SHOPIFY_ACCESS_TOKEN`, or a private `.secrets/shopify.json`:

   ```json
   {"shop":"your-store.myshopify.com","access_token":"YOUR_OWN_ADMIN_TOKEN"}
   ```

   If the token expires, include its numeric UTC `expires_at` and refresh it using
   your app's actual supported auth flow. The helper does not invent a refresh
   token flow or treat every token as permanent.
5. Run `python scripts/support.py doctor`. It checks the exact store and every
   configured required read scope without changing store data.

The setup client permits reads only, refuses credential-bearing redirects and
never logs a token. The optional legacy token helper can populate the ignored
`.shopify-credentials` bridge for older Node clients; it does not ship a token.

## Apps used by other merchants

This repository is source code, not one shared multi-merchant Shopify app. Each
installer can create their own app for their store. If you instead distribute a
hosted app to unrelated merchants, implement Shopify's supported distribution,
OAuth/installation and protected-data approval requirements. A client secret
grant for a same-organization app is not a universal cross-merchant shortcut.

## Optional actions and historical access

- Order history beyond the normal 60-day window requires approved
  `read_all_orders` in addition to the normal order scope. Declare it in
  `required_read_scopes` only if your approved workflow needs it. A “not found”
  result outside your access window is not proof the customer has no order.
- Add write permissions only for an approved workflow, such as `write_orders`,
  `write_order_edits`, or the appropriate customer/return scope. Check the exact
  mutation's documented access requirements and staff permissions first.
- Refund/cancellation permissions do not authorize a specific payment. Review
  current intent, original currency, line allocation, prior refunds and journals;
  plan once, execute once, then verify actual transactions.
- Paginate every order/line/fulfilment connection needed for a decision. A
  `hasNextPage` result is not a complete allocation. The optional lookup scripts
  retain their fail-closed coverage checks.

## Sources

- [App authentication](https://shopify.dev/docs/apps/build/authentication-authorization)
- [Same-organization client credentials grant](https://shopify.dev/docs/apps/build/authentication-authorization/client-credentials-grant)
- [Standalone app authorization](https://shopify.dev/docs/apps/build/authentication-authorization/authenticate-standalone-apps)
- [Access scopes](https://shopify.dev/docs/api/usage/access-scopes)
- [API versioning](https://shopify.dev/docs/api/usage/versioning)
