#!/usr/bin/env node

/**
 * Set up Win-Back Flow in Klaviyo
 * 
 * Creates 3 templates + 1 flow with delays
 * Flow triggers on custom metric: order_received
 * Sequence: Day 0 (thank you), Day 7 (review), Day 21 (upsell)
 * 
 * Run: node setup-flow.js
 */

const fs = require('fs');
const https = require('https');

const KLAVIYO_API = 'https://a.klaviyo.com/api';
const KLAVIYO_CREDS_FILE = `${process.env.SUPPORT_WORKSPACE || process.cwd()}/STORE/API/klaviyo/.klaviyo-credentials`;
const TEMPLATES_FILE = `${process.env.SUPPORT_WORKSPACE || process.cwd()}/STORE/SYSTEMS/email/templates.json`;

let klaviyoKey = '';

// Load Klaviyo credentials
try {
  const creds = JSON.parse(fs.readFileSync(KLAVIYO_CREDS_FILE, 'utf8'));
  klaviyoKey = creds.apiKey;
} catch (e) {
  console.error('Error loading Klaviyo credentials:', e.message);
  process.exit(1);
}

// HTTP helper
function httpRequest(method, path, body = null) {
  return new Promise((resolve, reject) => {
    const fullUrl = `${KLAVIYO_API}${path}`;
    const url = new URL(fullUrl);
    const options = {
      hostname: url.hostname,
      port: 443,
      path: url.pathname + url.search,
      method,
      headers: {
        'Authorization': `Klaviyo-API-Key ${klaviyoKey}`,
        'revision': '2026-01-15',
        'Content-Type': 'application/json'
      }
    };
    
    const req = https.request(options, (res) => {
      let data = '';
      res.on('data', chunk => data += chunk);
      res.on('end', () => {
        try {
          const parsed = data ? JSON.parse(data) : null;
          if (res.statusCode >= 200 && res.statusCode < 300) {
            resolve(parsed);
          } else {
            reject(new Error(`${res.statusCode}: ${data}`));
          }
        } catch (e) {
          reject(e);
        }
      });
    });
    
    req.on('error', reject);
    if (body) req.write(JSON.stringify(body));
    req.end();
  });
}

async function createTemplate(name, subject, previewText, fromEmail, fromLabel, replyTo, html) {
  console.log(`Creating template: ${name}...`);
  
  const body = {
    data: {
      type: 'template',
      attributes: {
        name,
        editor_type: 'CODE',
        html
      }
    }
  };
  
  const result = await httpRequest('POST', '/templates/', body);
  return result.data.id;
}

async function createFlow(name, templateIds) {
  console.log(`Creating flow: ${name}...`);
  
  // Flows typically must be created via UI, but we'll attempt via API
  // If this fails, we'll provide manual setup instructions
  
  const body = {
    data: {
      type: 'flow',
      attributes: {
        name,
        status: 'draft'
      }
    }
  };
  
  try {
    const result = await httpRequest('POST', '/flows/', body);
    return result.data.id;
  } catch (e) {
    console.warn(`Note: Flow creation via API may be limited. Manual UI setup may be required.`);
    console.warn(`Error: ${e.message}`);
    return null;
  }
}

async function main() {
  try {
    console.log('Starting Klaviyo flow setup...\n');
    
    // Load templates
    const templatesData = JSON.parse(fs.readFileSync(TEMPLATES_FILE, 'utf8'));
    const templates = templatesData.templates;
    
    const templateIds = {};
    
    // Create templates
    for (const tmpl of templates) {
      const id = await createTemplate(
        tmpl.name,
        tmpl.subject,
        tmpl.preview_text,
        tmpl.from_email,
        tmpl.from_label,
        tmpl.reply_to_email,
        tmpl.html
      );
      templateIds[tmpl.name] = id;
      console.log(`  ✓ Template ID: ${id}\n`);
    }
    
    // Save template IDs for later reference
    const configFile = `${process.env.SUPPORT_WORKSPACE || process.cwd()}/STORE/SYSTEMS/email/flow-config.json`;
    fs.writeFileSync(configFile, JSON.stringify({
      templates: templateIds,
      createdAt: new Date().toISOString(),
      flowName: 'Win-Back: Post-Purchase Sequence',
      triggerMetric: 'order_received',
      sequence: [
        { delay: 0, templateId: templateIds['Win-Back 1: Thank You + Care'], name: 'Day 0: Thank You' },
        { delay: 7, templateId: templateIds['Win-Back 2: Review Request'], name: 'Day 7: Review' },
        { delay: 21, templateId: templateIds['Win-Back 3: Cross-Sell Upsell'], name: 'Day 21: Upsell' }
      ],
      notes: 'Manual setup required in Klaviyo UI: Create flow, add trigger (metric=order_received), add 3 emails with delays'
    }, null, 2));
    
    console.log(`\n✓ Templates created successfully!`);
    console.log(`✓ Configuration saved to: ${configFile}`);
    console.log(`\n⚠️  NEXT STEPS (Manual):`);
    console.log(`\n1. Open Klaviyo UI`);
    console.log(`2. Go to Flows > Create Flow`);
    console.log(`3. Name: "Win-Back: Post-Purchase Sequence"`);
    console.log(`4. Add trigger: Custom Metric "order_received"`);
    console.log(`5. Add 3 emails in sequence:`);
    console.log(`   - Email 1 (delay 0 days): ${templateIds['Win-Back 1: Thank You + Care']}`);
    console.log(`   - Email 2 (delay 7 days): ${templateIds['Win-Back 2: Review Request']}`);
    console.log(`   - Email 3 (delay 21 days): ${templateIds['Win-Back 3: Cross-Sell Upsell']}`);
    console.log(`6. Set audience to all profiles matching trigger`);
    console.log(`7. Enable the flow\n`);
    
  } catch (e) {
    console.error('Error:', e.message);
    process.exit(1);
  }
}

main();
