#!/usr/bin/env node

/**
 * Order Archived Webhook Listener
 * 
 * Polls Shopify for orders archived in the last 24h
 * Fires custom event to Klaviyo: order_received
 * Triggers: post-purchase win-back flow (day 0 thank you, day 7 review, day 21 upsell)
 * 
 * Run: node order-archived-webhook.js
 * Optional workflow: configure your own schedule and timezone
 */

const fs = require('fs');
const https = require('https');

const STORE_URL = 'your-store.myshopify.com';
const CREDENTIALS_FILE = `${process.env.SUPPORT_WORKSPACE || process.cwd()}/STORE/API/shopify/.shopify-credentials`;
const KLAVIYO_CREDS_FILE = `${process.env.SUPPORT_WORKSPACE || process.cwd()}/STORE/API/klaviyo/.klaviyo-credentials`;
const STATE_FILE = `${process.env.SUPPORT_WORKSPACE || process.cwd()}/STORE/SYSTEMS/email/order-archived-state.json`;

let credentials = {};
let klaviyoKey = '';

// Load credentials
try {
  const shopifyCreds = JSON.parse(fs.readFileSync(CREDENTIALS_FILE, 'utf8'));
  credentials.accessToken = shopifyCreds.accessToken;
  
  const klaviyoCreds = JSON.parse(fs.readFileSync(KLAVIYO_CREDS_FILE, 'utf8'));
  klaviyoKey = klaviyoCreds.apiKey;
} catch (e) {
  console.error('Error loading credentials:', e.message);
  process.exit(1);
}

// Load state (track processed orders)
function loadState() {
  try {
    return JSON.parse(fs.readFileSync(STATE_FILE, 'utf8'));
  } catch {
    return { processedOrders: {}, lastRun: null };
  }
}

function saveState(state) {
  fs.writeFileSync(STATE_FILE, JSON.stringify(state, null, 2));
}

// Fetch archived orders from Shopify
async function getArchivedOrders() {
  return new Promise((resolve, reject) => {
    // Orders updated in last 24h, status closed (archived)
    const now = new Date();
    const yesterday = new Date(now - 24 * 60 * 60 * 1000);
    const updatedAt = yesterday.toISOString();
    
    const url = `https://${STORE_URL}/admin/api/2026-10/orders.json?status=closed&updated_at_min=${updatedAt}&limit=50`;
    
    const req = https.request(url, {
      method: 'GET',
      headers: { 'X-Shopify-Access-Token': credentials.accessToken }
    }, (res) => {
      let data = '';
      res.on('data', chunk => data += chunk);
      res.on('end', () => {
        try {
          resolve(JSON.parse(data).orders || []);
        } catch (e) {
          reject(e);
        }
      });
    });
    
    req.on('error', reject);
    req.end();
  });
}

// Fire custom event to Klaviyo
async function fireKlaviyoEvent(orderId, email, orderName) {
  return new Promise((resolve, reject) => {
    const payload = JSON.stringify({
      data: {
        type: 'event',
        attributes: {
          profile: {
            data: {
              type: 'profile',
              attributes: { email }
            }
          },
          metric: {
            data: {
              type: 'metric',
              attributes: { name: 'order_received' }
            }
          },
          properties: {
            order_id: orderId,
            order_name: orderName,
            timestamp: new Date().toISOString()
          }
        }
      }
    });
    
    const req = https.request('https://a.klaviyo.com/api/events/', {
      method: 'POST',
      headers: {
        'Authorization': `Klaviyo-API-Key ${klaviyoKey}`,
        'revision': '2026-01-15',
        'Content-Type': 'application/json',
        'Content-Length': Buffer.byteLength(payload)
      }
    }, (res) => {
      let data = '';
      res.on('data', chunk => data += chunk);
      res.on('end', () => {
        if (res.statusCode >= 200 && res.statusCode < 300) {
          resolve(true);
        } else {
          reject(new Error(`Klaviyo error: ${res.statusCode} ${data}`));
        }
      });
    });
    
    req.on('error', reject);
    req.write(payload);
    req.end();
  });
}

// Main
async function main() {
  const state = loadState();
  let eventCount = 0;
  
  try {
    console.log('[order-archived-webhook] Polling for archived orders...');
    const orders = await getArchivedOrders();
    
    if (!orders.length) {
      console.log('[order-archived-webhook] No new archived orders.');
      state.lastRun = new Date().toISOString();
      saveState(state);
      process.exit(0);
    }
    
    console.log(`[order-archived-webhook] Found ${orders.length} archived order(s). Processing...`);
    
    for (const order of orders) {
      const orderId = String(order.id);
      
      // Skip if already processed
      if (state.processedOrders[orderId]) {
        console.log(`[order-archived-webhook] Skipping ${order.name} (already processed)`);
        continue;
      }
      
      const email = order.email;
      if (!email) {
        console.log(`[order-archived-webhook] Skipping ${order.name} (no email)`);
        continue;
      }
      
      try {
        await fireKlaviyoEvent(orderId, email, order.name);
        state.processedOrders[orderId] = {
          name: order.name,
          email: email,
          processedAt: new Date().toISOString()
        };
        console.log(`[order-archived-webhook] ✓ ${order.name} → Klaviyo event fired`);
        eventCount++;
      } catch (e) {
        console.error(`[order-archived-webhook] ✗ ${order.name} failed:`, e.message);
      }
    }
    
    state.lastRun = new Date().toISOString();
    saveState(state);
    
    console.log(`[order-archived-webhook] Complete. ${eventCount} event(s) fired.`);
    process.exit(0);
  } catch (e) {
    console.error('[order-archived-webhook] Fatal error:', e.message);
    process.exit(1);
  }
}

main();
