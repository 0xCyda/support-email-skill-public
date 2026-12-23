#!/usr/bin/env node

const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');
const { createHash } = require('crypto');

const workspace = process.env.SUPPORT_WORKSPACE || require('path').resolve(__dirname, '../../../..');
const defaultCredsPath = path.join(workspace, 'STORE/API/shopify/.shopify-credentials');
const defaultLogoPath = process.env.SUPPORT_INVOICE_LOGO || path.join(workspace, 'assets/logo.png');
const defaultBrowserPath = '/usr/bin/google-chrome';
const defaultAbn = process.env.SUPPORT_TAX_REGISTRATION || '';
// Store merchandise confirmed taxable in the 18 November catalogue review.
// Match product IDs, not variant titles, so size edits and real exemptions stay distinct.
const auTaxableProducts = new Set([
  7651758801105, 7642284032209, 7647872155857, 7633960206545, 7634935447761,
  7633960239313, 7713966194897, 7647902499025, 7647846465745, 7768760647889,
  7770368868561, 7795579486417, 7806401773777, 7806928290001, 7806931304657,
  7808438698193,
]);

function parseArgs(argv) {
  const args = {
    order: '',
    outDir: '',
    credsPath: defaultCredsPath,
    logoPath: defaultLogoPath,
    browserPath: defaultBrowserPath,
    htmlOnly: false,
    abn: defaultAbn,
  };

  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--order' && argv[i + 1]) {
      args.order = argv[++i];
    } else if (arg === '--out-dir' && argv[i + 1]) {
      args.outDir = argv[++i];
    } else if (arg === '--shop-creds' && argv[i + 1]) {
      args.credsPath = argv[++i];
    } else if (arg === '--logo' && argv[i + 1]) {
      args.logoPath = argv[++i];
    } else if ((arg === '--chrome' || arg === '--chromium') && argv[i + 1]) {
      args.browserPath = argv[++i];
    } else if (arg === '--abn' && argv[i + 1]) {
      args.abn = argv[++i];
    } else if (arg === '--html-only') {
      args.htmlOnly = true;
    } else if (!arg.startsWith('--') && !args.order) {
      args.order = arg;
    } else {
      throw new Error(`Unknown or incomplete argument: ${arg}`);
    }
  }

  if (!args.order) {
    throw new Error('Missing required order number. Example: --order ORD12345');
  }

  return args;
}

function normalizeOrder(order) {
  const trimmed = String(order).trim();
  if (!trimmed) {
    throw new Error('Order number cannot be empty');
  }
  return trimmed.startsWith('#') ? trimmed : `#${trimmed}`;
}

function makeOutDir(explicitOutDir) {
  if (explicitOutDir) {
    return path.resolve(explicitOutDir);
  }
  const now = new Date();
  const yyyy = String(now.getFullYear());
  const mm = String(now.getMonth() + 1).padStart(2, '0');
  const dd = String(now.getDate()).padStart(2, '0');
  return path.join(workspace, 'tmp', `${yyyy}-${mm}-${dd}`);
}

function slugOrder(orderName) {
  return String(orderName).replace(/^#/, '').replace(/[^A-Za-z0-9_-]+/g, '-');
}

function globalMoney(value, currency = 'AUD') {
  return new Intl.NumberFormat('en-AU', {
    style: 'currency',
    currency,
    currencyDisplay: 'code',
  }).format(Number(value || 0));
}

function fmtDate(value) {
  return new Intl.DateTimeFormat('en-AU', {
    day: '2-digit',
    month: '2-digit',
    year: '2-digit',
    timeZone: process.env.SUPPORT_TIMEZONE || 'UTC',
  }).format(new Date(value));
}

function esc(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function readJson(filePath) {
  return JSON.parse(fs.readFileSync(filePath, 'utf8'));
}

function addressBlock(address, email) {
  if (!address) {
    return '';
  }
  const lines = [];
  if (address.name) lines.push(esc(address.name));
  if (address.company) lines.push(esc(address.company));
  if (address.address1) lines.push(esc(address.address1));
  if (address.address2) lines.push(esc(address.address2));

  const cityLine = [address.city, address.province_code || address.province, address.zip]
    .filter(Boolean)
    .map(esc)
    .join(' ');
  if (cityLine) lines.push(cityLine);
  if (address.country) lines.push(esc(address.country));
  if (email) lines.push(esc(email));

  return lines.map((line) => `<div>${line}</div>`).join('');
}

async function fetchJson(url, headers) {
  const response = await fetch(url, { headers });
  const text = await response.text();
  if (!response.ok) {
    throw new Error(`${response.status} ${text}`);
  }
  return JSON.parse(text);
}

function invoiceAmounts(raw) {
  const currency = raw.presentment_currency || raw.currency;
  if (!currency) throw new Error('Missing original checkout currency');
  const amount = (set, fallback) => {
    const recorded = currency === raw.currency ? set?.shop_money : set?.presentment_money;
    if (recorded && recorded.currency_code !== currency) throw new Error('Money currency mismatch');
    const value = recorded?.amount ?? (currency === raw.currency ? fallback : undefined);
    if (value == null || !Number.isFinite(Number(value))) {
      throw new Error(`Missing verified ${currency} amount`);
    }
    return Number(value);
  };
  const taxes = (lines) => (lines || []).map(t => ({ ...t, price: amount(t.price_set, t.price) }));
  return {
    ...raw, currency,
    current_total_price: amount(raw.current_total_price_set, raw.current_total_price),
    current_total_tax: amount(raw.current_total_tax_set, raw.current_total_tax),
    current_subtotal_price: amount(raw.current_subtotal_price_set, raw.current_subtotal_price),
    line_items: (raw.line_items || []).map(item => ({
      ...item,
      price: amount(item.price_set, item.price),
      total_discount: item.discount_allocations?.length
        ? item.discount_allocations.reduce((sum, d) => sum + amount(d.amount_set, d.amount), 0)
        : amount(item.total_discount_set, item.total_discount || 0),
      tax_lines: taxes(item.tax_lines),
    })),
    shipping_lines: (raw.shipping_lines || []).filter(line => !line.is_removed).map(line => ({
      ...line, price: amount(line.price_set, line.price),
      discounted_price: amount(line.discounted_price_set, line.discounted_price ?? line.price),
      discount_allocations: (line.discount_allocations || []).map(d => ({ ...d, amount: amount(d.amount_set, d.amount) })),
      tax_lines: taxes(line.tax_lines),
    })),
  };
}

function buildRows(order) {
  const itemRows = (order.line_items || []).filter(item => Number(item.current_quantity ?? item.quantity) > 0).map((item) => {
    const qty = Number(item.current_quantity ?? item.quantity);
    if (qty !== Number(item.quantity) && (Number(item.total_discount) || item.tax_lines.some(t => Number(t.price)))) {
      throw new Error('Partially removed discounted/taxed line needs reviewed current allocation');
    }
    const unit = Number(item.price || 0);
    const discount = Number(item.total_discount || 0);
    return {
      source: item,
      description: item.title,
      sku: item.sku || '',
      qty,
      unit,
      discount,
      total: qty * unit - discount,
      tax: (item.tax_lines || []).reduce((sum, line) => sum + Number(line.price || 0), 0),
    };
  });

  const shippingRows = (order.shipping_lines || []).map((line) => ({
    source: line,
    description: line.title || 'Shipping',
    sku: '',
    qty: 1,
    unit: Number(line.price || 0),
    discount: Number(
      (line.discount_allocations || []).reduce((sum, item) => sum + Number(item.amount || 0), 0)
    ),
    total: Number(line.discounted_price ?? line.price ?? 0),
    tax: (line.tax_lines || []).reduce((sum, tax) => sum + Number(tax.price || 0), 0),
  }));

  return { itemRows, shippingRows };
}

function isStandardGst(source) {
  const lines = source.tax_lines;
  return lines.length === 1 && lines[0].title === 'GST'
    && lines[0].rate === 0.1 && lines[0].channel_liable !== true;
}

function applyIncludedGst(order, itemRows, shippingRows) {
  if (order.shipping_address?.country_code !== 'AU' || order.taxes_included !== true
      || order.tax_exempt !== false) return;

  const affected = itemRows.filter(({ source, total, tax }) => total > 0 && tax === 0
    && source.gift_card === false && source.requires_shipping === true && source.taxable === false
    && auTaxableProducts.has(source.product_id) && isStandardGst(source));
  if (!affected.length) return;

  // Extract GST from each discounted line total, never add it to the payment.
  const digits = new Intl.NumberFormat('en-AU', { style: 'currency', currency: order.currency })
    .resolvedOptions().maximumFractionDigits;
  const scale = 10 ** digits;
  const includedGst = value => Math.round(Math.round(value * scale) / 11) / scale;
  for (const row of affected) row.tax = includedGst(row.total);

  // Shopify can allocate only part of freight GST when a shipped item was misflagged.
  const shipped = itemRows.filter(row => row.total > 0 && row.source.requires_shipping);
  for (const row of shippingRows.filter(row => row.total > 0)) {
    if (!isStandardGst(row.source) || !shipped.every(item => isStandardGst(item.source)
        && (item.source.taxable === true || affected.includes(item)))) {
      throw new Error('Freight GST allocation on corrected merchandise needs review');
    }
    row.tax = includedGst(row.total);
  }
}

function invoiceBreakdown(order) {
  const { itemRows, shippingRows } = buildRows(order);
  const allRows = itemRows.concat(shippingRows);
  const total = Number(order.current_total_price);
  const tax = Number(order.current_total_tax);
  if (!Number.isFinite(total) || !Number.isFinite(tax)) {
    throw new Error('Order is missing valid current total or tax amounts');
  }
  const near = (a, b) => Math.abs(a - b) < 0.011;
  const recordedLineTax = allRows.reduce((sum, row) => sum + row.tax, 0);
  if (!near(itemRows.reduce((s, r) => s + r.total, 0), order.current_subtotal_price)
      || !near(recordedLineTax, tax)
      || !near(allRows.reduce((s, r) => s + r.total, 0) + (order.taxes_included ? 0 : tax), total)) {
    throw new Error('Current line amounts do not reconcile with order totals; invoice held for review');
  }
  applyIncludedGst(order, itemRows, shippingRows);
  return {
    allRows,
    shipping: shippingRows.reduce((sum, row) => sum + row.total, 0),
    // Preserve the recorded total, including any rounding, except for the corrected difference.
    tax: tax + (allRows.reduce((sum, row) => sum + row.tax, 0) - recordedLineTax),
  };
}

function buildHtml({ order, shop, abn, logoDataUri, breakdown }) {
  const { allRows, tax } = breakdown;
  const total = order.current_total_price;
  const money = value => globalMoney(value, order.currency);
  const taxLabel = order.shipping_address?.country_code === 'AU' ? 'GST' : 'Tax';
  const priceBasis = `${order.taxes_included ? 'incl.' : 'excl.'} ${taxLabel}`;
  const paymentStatus = String(order.financial_status || '').replace(/_/g, ' ').toUpperCase();
  const footer = [
    order.financial_status === 'paid' ? 'Please retain this tax invoice as proof of purchase.' : '',
    'For order support, returns or warranty enquiries, contact support@example.com and quote your invoice number.',
    'Our team can also assist with sizing, fitting and product care.',
    'If you’re reporting a product issue, a brief description and any relevant photos can help us resolve it promptly.',
  ].filter(Boolean).join(' ');
  const supplierCityLine = [shop.city, shop.province_code || shop.province, shop.zip]
    .filter(Boolean)
    .map(esc)
    .join(' ');

  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Tax Invoice ${esc(order.name)}</title>
  <style>
    :root {
      --ink: #111;
      --muted: #545454;
      --line: #ddd;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: Helvetica, Arial, sans-serif;
      font-size: 9pt;
      line-height: 1.35;
      color: var(--ink);
      background: #fff;
    }
    .page {
      width: 100%;
    }
    .header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 16pt;
    }
    .logo-wrap img {
      width: 144pt;
      height: auto;
      display: block;
    }
    .header h1 {
      margin: 0;
      font-size: 22pt;
      line-height: 1.15;
      text-align: right;
    }
    .parties {
      display: grid;
      grid-template-columns: 1fr 1fr 1fr;
      gap: 18pt;
      margin-top: 27pt;
      break-inside: avoid;
    }
    .supplier {
      text-align: right;
    }
    .label {
      font-size: 7.5pt;
      text-transform: uppercase;
      color: var(--muted);
      margin-bottom: 11pt;
    }
    .stack {
      font-size: 9pt;
      line-height: 1.35;
      overflow-wrap: anywhere;
    }
    .stack > div:first-child {
      font-weight: 700;
    }
    .metadata {
      display: grid;
      grid-template-columns: 118pt 1fr;
      gap: 5pt 0;
      margin: 23pt 0 25pt;
      break-inside: avoid;
    }
    .metadata dt, .metadata dd {
      margin: 0;
    }
    .payment-status {
      font-weight: 700;
    }
    .items {
      width: 100%;
      border-collapse: collapse;
      table-layout: fixed;
      font-size: 9pt;
    }
    .items thead {
      display: table-header-group;
    }
    .items th {
      text-align: left;
      font-weight: 700;
      padding: 6pt 5pt 7pt;
      border-bottom: 0.7pt solid var(--ink);
      vertical-align: bottom;
    }
    .items th small {
      display: block;
      font-size: 7pt;
      font-weight: 400;
    }
    .items td {
      padding: 6pt 5pt;
      border-bottom: 0.35pt solid var(--line);
      vertical-align: top;
    }
    .items tr { break-inside: avoid; }
    .desc {
      overflow-wrap: anywhere;
    }
    .sub {
      color: var(--muted);
      font-size: 7.5pt;
      margin-top: 2pt;
    }
    .items .num {
      text-align: right;
      white-space: nowrap;
    }
    .summary {
      margin-left: auto;
      width: 235pt;
      margin-top: 11pt;
      break-inside: avoid;
      background: #fff;
    }
    .summary-row {
      display: flex;
      justify-content: space-between;
      gap: 12pt;
      padding: 4pt 5pt;
    }
    .summary-row > :last-child {
      white-space: nowrap;
    }
    .summary-row.total {
      border-top: 0.7pt solid var(--ink);
      margin-top: 2pt;
      padding-top: 8pt;
      font-size: 12pt;
      font-weight: 700;
    }
    .footer {
      margin-top: 30mm;
      border-top: 0.5pt solid var(--ink);
      padding-top: 9pt;
      font-size: 8pt;
      line-height: 1.45;
    }
    .footer p { margin: 0; }
    @page {
      size: A4;
      margin: 16mm 14mm 32mm;
      @top-right {
        content: "Page " counter(page);
        font: 7.5pt Helvetica, Arial, sans-serif;
        color: #111;
      }
      @bottom-left {
        content: ${JSON.stringify(footer)};
        font: 8pt Helvetica, Arial, sans-serif;
        line-height: 1.45;
        text-align: left;
        white-space: normal;
        vertical-align: top;
        width: 100%;
        border-top: 0.5pt solid #111;
        margin-top: 8mm;
        padding-top: 9pt;
      }
    }
    @media print { .footer { display: none; } }
    @media screen {
      body { max-width: 182mm; margin: 16mm auto; }
    }
  </style>
</head>
<body>
  <div class="page">
    <div class="header">
      <div class="logo-wrap">
        <img src="${logoDataUri}" alt="Your Store">
      </div>
      <h1>Tax Invoice ${esc(slugOrder(order.name))}</h1>
    </div>

    <div class="parties">
      <div>
        <div class="label">Bill To</div>
        <div class="stack">${addressBlock(
          order.billing_address || order.customer?.default_address,
          order.email || order.contact_email
        )}</div>
      </div>
      <div>
        <div class="label">Ship To</div>
        <div class="stack">${addressBlock(
          order.shipping_address || order.billing_address,
          ''
        )}</div>
      </div>
      <div class="supplier">
        <div class="label">Supplier</div>
        <div class="stack">
          <div><strong>Your Store</strong></div>
          <div>ABN ${esc(abn)}</div>
          <div>${esc(shop.address1 || '')}</div>
          ${shop.address2 ? `<div>${esc(shop.address2)}</div>` : ''}
          ${supplierCityLine ? `<div>${supplierCityLine}</div>` : ''}
          <div>${esc(shop.country_name || shop.country || '')}</div>
          <div>${esc(shop.customer_email || 'support@example.com')}</div>
        </div>
      </div>
    </div>

    <dl class="metadata">
      <dt>Invoice number</dt><dd>${esc(order.name.replace(/^#/, ''))}</dd>
      <dt>Invoice date</dt><dd>${esc(fmtDate(order.processed_at || order.created_at))}</dd>
      <dt>Payment status</dt><dd class="payment-status">${esc(paymentStatus)}</dd>
      <dt>Currency</dt><dd>${esc(order.currency)}</dd>
    </dl>

    <table class="items">
      <colgroup>
        <col style="width: 32%"><col style="width: 5%">
        <col style="width: 16%"><col style="width: 16%">
        <col style="width: 14%"><col style="width: 17%">
      </colgroup>
      <thead>
        <tr>
          <th>Description</th>
          <th class="num">Qty</th>
          <th class="num">Unit price<small>${esc(priceBasis)}</small></th>
          <th class="num">Discount<small>${esc(priceBasis)}</small></th>
          <th class="num">${taxLabel}<small>${order.taxes_included ? 'included' : 'added'}</small></th>
          <th class="num">Line total<small>${esc(priceBasis)}</small></th>
        </tr>
      </thead>
      <tbody>
        ${allRows
          .map(
            (row) => `<tr>
          <td>
            <div class="desc">${esc(row.description)}</div>
            ${row.sku ? `<div class="sub">SKU: ${esc(row.sku)}</div>` : ''}
          </td>
          <td class="num">${esc(row.qty)}</td>
          <td class="num">${esc(money(row.unit))}</td>
          <td class="num">${esc(money(row.discount))}</td>
          <td class="num">${esc(money(row.tax))}</td>
          <td class="num">${esc(money(row.total))}</td>
        </tr>`
          )
          .join('')}
      </tbody>
    </table>

    <div class="summary">
      <div class="summary-row">
        <span>Total excluding ${taxLabel}</span>
        <span>${esc(money(total - tax))}</span>
      </div>
      <div class="summary-row">
        <span>${taxLabel}</span>
        <span>${esc(money(tax))}</span>
      </div>
      <div class="summary-row total">
        <span>Total including ${taxLabel}</span>
        <span>${esc(money(order.current_total_price))}</span>
      </div>
    </div>

  </div>
  <footer class="footer"><p>${esc(footer)}</p></footer>
</body>
</html>`;
}

function renderPdf(browserPath, html, pdfPath) {
  if (!fs.existsSync(browserPath)) {
    throw new Error(`PDF browser not found at ${browserPath}`);
  }

  const profilePath = fs.mkdtempSync(path.join(os.tmpdir(), 'your-store-invoice-'));
  try {
    const htmlPath = path.join(profilePath, 'invoice.html');
    const freshPdf = path.join(profilePath, 'invoice.pdf');
    fs.writeFileSync(htmlPath, html);
    execFileSync(browserPath, [
      '--headless=new',
      '--disable-gpu',
      '--no-sandbox',
      `--user-data-dir=${profilePath}`,
      '--run-all-compositor-stages-before-draw',
      '--virtual-time-budget=2000',
      '--no-pdf-header-footer',
      `--print-to-pdf=${freshPdf}`,
      `file://${htmlPath}`,
    ], { stdio: 'ignore' });
    const data = fs.readFileSync(freshPdf);
    if (!data.subarray(0, 5).equals(Buffer.from('%PDF-'))) throw new Error('Invalid invoice PDF');
    fs.writeFileSync(pdfPath, data);
    return createHash('sha256').update(data).digest('hex');
  } finally {
    fs.rmSync(profilePath, { recursive: true, force: true });
  }
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const orderName = normalizeOrder(args.order);
  const outDir = makeOutDir(args.outDir);

  fs.mkdirSync(outDir, { recursive: true });

  const creds = readJson(args.credsPath);
  const headers = { 'X-Shopify-Access-Token': creds.accessToken };

  const [orderData, shopData] = await Promise.all([
    fetchJson(
      `https://${creds.storeUrl}/admin/api/2026-10/orders.json?status=any&name=${encodeURIComponent(
        orderName
      )}`,
      headers
    ),
    fetchJson(`https://${creds.storeUrl}/admin/api/2026-10/shop.json`, headers),
  ]);

  const matches = (orderData.orders || []).filter(
    (candidate) => candidate.name.toUpperCase() === orderName.toUpperCase()
  );
  if (matches.length !== 1) {
    throw new Error(`Expected exactly one matching order: ${orderName}`);
  }
  const order = invoiceAmounts(matches[0]);

  const shop = shopData.shop || {};
  const baseName = `tax-invoice-${slugOrder(order.name)}`;
  const htmlPath = path.join(outDir, `${baseName}.html`);
  const jsonPath = path.join(outDir, `${baseName}.json`);
  const pdfPath = path.join(outDir, `${baseName}.pdf`);
  const logoDataUri = `data:image/png;base64,${fs.readFileSync(args.logoPath).toString('base64')}`;

  const breakdown = invoiceBreakdown(order);
  const html = buildHtml({
    order,
    shop,
    abn: args.abn,
    logoDataUri,
    breakdown,
  });

  const snapshot = {
    abn: args.abn,
    orderName: order.name,
    createdAt: order.created_at,
    processedAt: order.processed_at,
    total: order.current_total_price,
    currency: order.currency,
    format: 'your-store-tax-invoice-v2',
    template: 'your-store-b2b-style-v1',
    gst: Number(breakdown.tax.toFixed(6)),
    recordedTax: order.current_total_tax,
    htmlPath,
    jsonPath,
    pdfPath: args.htmlOnly ? null : pdfPath,
  };

  fs.writeFileSync(htmlPath, html);
  if (!args.htmlOnly) {
    snapshot.pdfSha256 = renderPdf(args.browserPath, html, pdfPath);
  }
  fs.writeFileSync(jsonPath, JSON.stringify(snapshot, null, 2));

  process.stdout.write(`${JSON.stringify(snapshot, null, 2)}\n`);
}

if (require.main === module) {
  main().catch((error) => {
    process.stderr.write(`${error.stack || error.message}\n`);
    process.exit(1);
  });
}

module.exports = { invoiceAmounts, invoiceBreakdown, buildHtml };
