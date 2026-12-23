# Claude + official Shopify connector

Use Shopify's official connector when you want Claude to look up store context
interactively. Use the Admin API setup for unattended Python scripts.

## Connect

1. Open Shopify's [official Claude connector instructions](https://help.shopify.com/en/manual/ai-powered-tools/connecting-ai-tools/shopify-connector-for-claude)
   and follow the install link into Claude. Alternatively find the official
   Shopify entry in Claude's connectors UI. UI availability depends on your plan
   and workspace policy; an administrator may need to allow it.
2. Sign in to the correct Shopify store and review the requested access. Prefer
   read access for support lookup. No custom API key is required for this path.
3. Enable the connector in the current conversation. Ask: “Using Shopify, show
   the name and myshopify domain of the store you're connected to.” Verify it.
4. Load this skill and your support policy in Claude. Set `shopify.mode` to
   `claude_connector` in the local configuration if also using the Gmail scanner.

## Agent routing contract

When this mode is selected, inspect the actual Shopify tools exposed in the
current Claude conversation. Use those tools for exact order, product, customer
and fulfilment reads they support. State the source and verify the selected
store; a prior chat can retain an earlier store connection after switching.
Use complete pagination where the tool offers it. If a lookup is incomplete,
stop that decision and obtain a full API/admin read rather than guessing.

Do not fabricate tool names, call a generic shopping/storefront search as if it
were a merchant Admin read, or export/reuse the connector's OAuth token. This
repo does not contain a proxy into Claude's private connector session. Python's
`doctor` explicitly reports that verification must happen inside Claude.

Example request:

> Using Shopify, verify the connected store and retrieve the exact order
> referenced by this customer. Read its line items, fulfilment, payment currency
> and relevant policy. Draft a reply under my configured support rules. Do not
> change the order or send the email until I approve.

## Important limits

Shopify documents that connected AI tools cannot issue refunds, cancel/capture
orders, mark orders paid, process returns or create/adjust gift cards. Those
actions must use an authorized Admin API workflow or Shopify admin. Never say
one happened merely because Claude drafted a reply.

The connector also does not provide Gmail or a scheduler. Connect Gmail
separately. A local/API tool-capable agent is required to execute this repo's
scripts; a plain Claude web chat cannot run them just from a file upload.

Read [Shopify's authorization guidance](https://help.shopify.com/en/manual/ai-powered-tools/connecting-ai-tools/authorizing-access)
and [connector considerations](https://help.shopify.com/en/manual/ai-powered-tools/connecting-ai-tools/considerations)
for current permissions, data sharing, store switching and unsupported actions.
