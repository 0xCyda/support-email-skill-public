#!/usr/bin/env node

import fs from 'node:fs';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { readGraphql } from './support-read-retry.mjs';

const WORKSPACE = process.env.SUPPORT_WORKSPACE || decodeURIComponent(new URL('../../../..', import.meta.url).pathname).replace(/\/$/, '');
const CREDENTIALS = `${WORKSPACE}/STORE/API/shopify/.shopify-credentials`;
const API_VERSION = '2026-07';

function parseArgs(argv) {
  if (argv.includes('--help')) {
    console.log('Read-only complete order lookup: --order-number ORD12345 | --email customer@example.com | --name "Full Name" | --phone number');
    process.exit(0);
  }
  const values = {};
  for (let index = 0; index < argv.length; index += 1) {
    const token = argv[index];
    if (!token.startsWith('--')) throw new Error(`Unexpected argument: ${token}`);
    const key = token.slice(2);
    const value = argv[index + 1];
    if (!value || value.startsWith('--')) throw new Error(`Missing value for --${key}`);
    values[key] = value;
    index += 1;
  }
  return values;
}

function normaliseText(value) {
  return String(value || '')
    .normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '')
    .replace(/[^a-zA-Z0-9]+/g, ' ')
    .trim()
    .toLowerCase();
}

function normalisePhone(value) {
  const digits = String(value || '').replace(/\D/g, '');
  return digits.length > 9 ? digits.slice(-9) : digits;
}

function fullName(value) {
  return normaliseText(`${value?.first_name || value?.firstName || ''} ${value?.last_name || value?.lastName || ''}`);
}

function compactOrder(order, matchMethods = []) {
  const lineItems = order.lineItems?.nodes || order.line_items || [];
  const shippingAddress = order.shippingAddress || order.shipping_address || {};
  const fulfillments = order.fulfillments || [];
  return {
    order_id: order.id,
    order_email: order.email || '',
    order_number: order.name,
    confirmation_number: order.confirmationNumber || null,
    customer: {
      first_name: order.customer?.firstName || order.customer?.first_name || '',
      last_name: order.customer?.lastName || order.customer?.last_name || '',
      email: order.customer?.email || order.email || '',
    },
    created_at: order.createdAt || order.created_at,
    financial_status: order.displayFinancialStatus || order.financial_status,
    fulfillment_status: order.displayFulfillmentStatus || order.fulfillment_status || 'UNFULFILLED',
    cancelled_at: order.cancelledAt || order.cancelled_at || null,
    destination_country_code: shippingAddress.countryCodeV2 || shippingAddress.country_code || '',
    match_methods: [...new Set(matchMethods)].sort(),
    line_items: lineItems.map((item) => ({
      id: item.id || null,
      title: item.title,
      variant_title: item.variantTitle || item.variant_title || '',
      sku: item.sku || '',
      current_variant_sku: item.variant?.sku || '',
      quantity: item.quantity,
      current_quantity: item.currentQuantity ?? item.current_quantity ?? item.quantity,
      unfulfilled_quantity: item.unfulfilledQuantity ?? item.unfulfilled_quantity ?? null,
      requires_shipping: item.requiresShipping ?? item.requires_shipping ?? null,
      product_id: item.variant?.product?.id || null,
      original_unit_price: item.originalUnitPriceSet?.presentmentMoney || null,
      paid_unit_price: item.discountedUnitPriceSet?.presentmentMoney || null,
      main_bundle_offer: (item.customAttributes || []).some(attribute => {
        if (attribute.key !== '__rapi_offer') return false;
        try { return JSON.parse(attribute.value).main === true; } catch { return false; }
      }),
      fulfillment_status: item.fulfillment_status || '',
    })),
    line_items_complete: order.lineItems ? order.lineItems.pageInfo?.hasNextPage === false : true,
    fulfillments: fulfillments.map((fulfillment) => ({
      created_at: fulfillment.createdAt || fulfillment.created_at,
      status: fulfillment.status,
      requires_shipping: fulfillment.requiresShipping ?? null,
      line_allocations_complete: fulfillment.fulfillmentLineItems
        ? fulfillment.fulfillmentLineItems.pageInfo?.hasNextPage === false : false,
      line_allocations: (fulfillment.fulfillmentLineItems?.nodes || []).map((item) => ({
        line_item_id: item.lineItem?.id || null,
        quantity: item.quantity,
      })),
      tracking_info: (fulfillment.trackingInfo || []).map((item) => ({
        company: item.company,
        number: item.number,
        url: item.url,
      })),
    })),
  };
}

const args = parseArgs(process.argv.slice(2));
const wanted = {
  orderNumber: String(args['order-number'] || '').replace(/^#/, '').trim(),
  email: String(args.email || '').trim().toLowerCase(),
  name: normaliseText(args.name),
  phone: normalisePhone(args.phone),
};

if (!Object.values(wanted).some(Boolean)) {
  throw new Error('Provide at least one of --order-number, --email, --name, or --phone');
}

function credentials() {
  const saved = JSON.parse(fs.readFileSync(CREDENTIALS, 'utf8'));
  const store = saved.storeUrl || saved.store;
  const accessToken = saved.accessToken || saved.token;
  if (!/^[a-zA-Z0-9-]+\.myshopify\.com$/.test(store || '') || !accessToken) {
    throw new Error('Shopify credentials are incomplete or host is invalid');
  }
  return { store, accessToken };
}
let refreshPromise;
function refreshAuth(remaining) {
  // Coalesce concurrent identifier searches onto one installed refresh flow.
  refreshPromise ??= promisify(execFile)('node', [`${WORKSPACE}/STORE/API/shopify/shopify-token-refresh.js`],
    { timeout: Math.min(30000, remaining) }).catch(() => { throw new Error('Shopify authentication recovery failed'); });
  return refreshPromise;
}

const lookupDeadline = Date.now() + 80000;
let requests = 0;
async function graphql(query, variables) {
  if (/^\s*mutation\b/i.test(query)) throw new Error('Order lookup is read-only');
  return readGraphql(async timeout => {
    const { store, accessToken } = credentials();
    requests += 1;
    return fetch(`https://${store}/admin/api/${API_VERSION}/graphql.json`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Shopify-Access-Token': accessToken,
      },
      body: JSON.stringify({ query, variables }),
      signal: AbortSignal.timeout(Math.max(1, Math.floor(timeout))),
    });
  }, { deadline: lookupDeadline, refreshAuth });
}

const ORDER_FIELDS = `
  id
  email
  name
  confirmationNumber
  customer { firstName lastName email }
  createdAt
  displayFinancialStatus
  displayFulfillmentStatus
  cancelledAt
  shippingAddress { countryCodeV2 }
  lineItems(first: 50) { nodes { id title sku variantTitle quantity currentQuantity unfulfilledQuantity requiresShipping
    customAttributes { key value } variant { sku product { id } }
    originalUnitPriceSet { presentmentMoney { amount currencyCode } }
    discountedUnitPriceSet { presentmentMoney { amount currencyCode } }
  } pageInfo { hasNextPage endCursor } }
  fulfillments { createdAt status requiresShipping fulfillmentLineItems(first: 100) {
    nodes { quantity lineItem { id } } pageInfo { hasNextPage }
  } trackingInfo { company number url } }
`;

async function searchOrdersByNumber(orderNumber) {
  if (!orderNumber) return [];
  const query = `query($query: String!, $after: String) {
    orders(first: 10, after: $after, query: $query, sortKey: CREATED_AT, reverse: true) {
      nodes { ${ORDER_FIELDS} }
      pageInfo { hasNextPage endCursor }
    }
  }`;
  const nodes = [];
  let after = null;
  do {
    const data = await graphql(query, { query: `name:${JSON.stringify(orderNumber)}`, after });
    nodes.push(...data.orders.nodes);
    after = data.orders.pageInfo.hasNextPage ? data.orders.pageInfo.endCursor : null;
  } while (after);
  return nodes
    .filter((order) => String(order.name || '').replace(/^#/, '') === orderNumber)
    .map((order) => ({ order, methods: ['order_number'] }));
}

async function searchCustomers(searchTerm, method) {
  const query = `query($query: String!, $after: String) {
    customers(first: 100, after: $after, query: $query) {
      nodes {
        id
        firstName
        lastName
        email
        phone
      }
      pageInfo { hasNextPage endCursor }
    }
  }`;
  const customerIds = [];
  let after = null;
  do {
    const data = await graphql(query, { query: searchTerm, after });
    for (const customer of data.customers.nodes) {
      const exact = method === 'email'
        ? String(customer.email || '').trim().toLowerCase() === wanted.email
        : method === 'phone'
          ? normalisePhone(customer.phone) === wanted.phone
          : fullName(customer) === wanted.name;
      if (!exact) continue;
      customerIds.push(customer.id);
    }
    after = data.customers.pageInfo.hasNextPage ? data.customers.pageInfo.endCursor : null;
  } while (after);

  const groups = await Promise.all(customerIds.map(id => customerOrders(id)));
  return groups.flat().map(order => ({order, methods: [`customer_${method}`]}));
}

const orderPromises = new Map();
function customerOrders(id) {
  if (!orderPromises.has(id)) orderPromises.set(id, fetchCustomerOrders(id));
  return orderPromises.get(id);
}

async function fetchCustomerOrders(id) {
  const matches = [];
  const orderQuery = `query($id: ID!, $after: String) {
    customer(id: $id) {
      orders(first: 10, after: $after, sortKey: CREATED_AT, reverse: true) {
        nodes { ${ORDER_FIELDS} }
        pageInfo { hasNextPage endCursor }
      }
    }
  }`;
    let orderAfter = null;
    do {
      const data = await graphql(orderQuery, { id, after: orderAfter });
      const connection = data.customer?.orders;
      if (!connection) throw new Error('Customer orders disappeared during lookup; search incomplete');
      for (const order of connection.nodes) matches.push(order);
      orderAfter = connection.pageInfo.hasNextPage ? connection.pageInfo.endCursor : null;
    } while (orderAfter);
  return matches;
}

const searches = [];
if (wanted.orderNumber) searches.push(searchOrdersByNumber(wanted.orderNumber));
if (wanted.email) searches.push(searchCustomers(`email:${JSON.stringify(wanted.email)}`, 'email'));
if (wanted.phone) searches.push(searchCustomers(`phone:${JSON.stringify(args.phone)}`, 'phone'));
if (wanted.name) searches.push(searchCustomers(String(args.name).trim(), 'name'));

const groups = await Promise.all(searches);
const byOrder = new Map();
for (const group of groups) {
  for (const result of group) {
    const key = String(result.order.name || '');
    const existing = byOrder.get(key);
    if (existing) existing.methods.push(...result.methods);
    else byOrder.set(key, { order: result.order, methods: [...result.methods] });
  }
}

const orders = [...byOrder.values()]
  .filter(({order}) => !wanted.orderNumber || String(order.name || '').replace(/^#/, '') === wanted.orderNumber)
  .map(({ order, methods }) => compactOrder(order, methods))
  .sort((left, right) => String(right.created_at).localeCompare(String(left.created_at)));

console.log(JSON.stringify({
  status: 'ok',
  search_complete: orders.every(o => o.line_items_complete),
  requests_made: requests,
  identifiers_checked: Object.entries(wanted).filter(([, value]) => Boolean(value)).map(([key]) => key),
  match_count: orders.length,
  resolution: orders.length === 1 ? 'unique' : orders.length === 0 ? 'not_found' : 'ambiguous',
  orders,
}, null, 2));
