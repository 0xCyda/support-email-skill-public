# Tailor this to your support

1. **Identity:** store name/domain, primary mailbox, verified aliases, signature,
   timezone and order prefix. Remove example domains from your private config.
   Keep the [writing and reply-quality guide](writing-guide.md); customise its
   locale and voice explicitly rather than discarding the reusable rules.
2. **Policy:** fill in every TODO in your private policy. Use your real return
   addresses and market terms. No previous merchant's address, price, stockist
   promise, remedies or permissions are provided.
3. **Orders and products:** map your actual product IDs/SKUs, variants, bundles,
   gifts and purchase-time promotions. Verify both physical units and paid
   allocation. The retained `SampleProduct`/footwear/size examples are algorithms
   and fixtures, not your catalogue or promises.
4. **Amounts and cutoffs:** inspect the optional handlers' example bundle rules,
   percentages, business-day timing, return windows and shipping treatment. Put
   your approved values into a maintained adapter/config before enabling it.
5. **Authorization:** define which support replies/actions may run unattended.
   Enable only the permissions needed. Live refund plans still require exact
   eligibility, original currency, prior-refund reconciliation and proof.
6. **Warehouse/carriers:** supply your own chat/channel or API adapter, staff
   identifiers, exact message format, carrier credentials and tracking-link rules.
   A visible draft or chat title alone is not proof of a sent instruction.
7. **Optional campaigns:** rewrite review/affiliate templates and destination
   links; review marketing consent, incentives and platform policies. Those
   legacy scripts are not enabled by the support schedule.

Search the retained code for `SampleProduct`, `ORD`, `TODO`, `example.com`,
`example.invalid`, `CONFIGURE_LOCAL_SECRET`, `YOUR_`, and constants such as
`RETURN`, `DISCOUNT`, `DAYS`, `PERCENT`, `GROUP_NAME` before turning on an adapter.
Some specialist scripts intentionally require adaptation in code, not just an
identity replacement. Do not enable them to discover their assumptions in a live
mailbox. Add synthetic regression cases for your catalogue and policy first.
