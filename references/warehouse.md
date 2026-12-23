# Warehouse messaging: WhatsApp Web or your preferred channel

Optional. The Gmail/Shopify setup does not need a warehouse chat unless your
support policy calls for supplier questions, address changes or reshipments.
The retained handoff scripts currently implement **WhatsApp Web** browser UI
navigation. Another platform needs its own reviewed adapter; changing only the
URL does not make WhatsApp selectors work on Slack, Teams or another inbox.

## WhatsApp Web setup

1. Choose a trusted computer and persistent browser profile for the workflow.
   Install/configure your agent's supported browser-control tool. The included
   Windows/WSL Browser Harness bridge is optional, not the only possible runtime.
   Configure its executable/profile paths for **your** machine. Keep remote
   debugging local/loopback; do not expose an authenticated browser port publicly.
2. Open [WhatsApp Web](https://web.whatsapp.com/) in that profile and link your
   account yourself using WhatsApp's Linked devices flow. Never share login QR
   codes, session cookies, browser profiles or authentication backups in Git/chat.
   The code does not create a WhatsApp account or copy anyone else's session.
3. Add/join the authorized warehouse group or supplier conversation. In private
   `config/support.local.json`, keep `warehouse.url` and `allowed_hosts` pinned
   to `web.whatsapp.com`, set `warehouse.method` to `whatsapp_web`, and set
   `legacy.warehouse_chat` to the **exact** intended chat title. Titles can be
   duplicated: also verify members/supplier identity before enabling sends.
4. Grant your agent browser access to this chosen profile through its normal
   permissions. Keep `warehouse.enabled` false until the read-only checks pass.
   Review `size-change-whatsapp.py`, `warehouse-address-requests.py` and
   `support_warehouse_inquiries.py` plus their browser bridge. Map the retained
   adapter to your browser-control runtime; do not assume Windows paths on macOS.
5. Read-only test: open the expected chat, verify its header and participant
   identity, read the relevant order history including older loaded messages,
   and inspect the composer for a draft. This must not send anything, overwrite
   draft text or mark an incomplete history read as complete.
6. With explicit authorization, send **one test instruction** agreed with the
   recipient. Verify it in the exact chat as an outgoing accepted message. A
   click, typed text or screenshot of the composer is not send evidence. Record
   its identity/raw text/status privately; distinguish acceptance from delivery,
   read status and actual fulfilment.
7. Verify task-owned tab cleanup, including on errors. Preserve pre-existing tabs
   and any human draft. Only then enable this deployment's approved warehouse
   workflow and the matching legacy profile permissions.

`warehouse.enabled` and method fields document your deployment's selected
adapter. The portable Gmail scanner does **not** automatically run browser chat
checks. Your agent's full workflow must explicitly perform every required
warehouse step before it reports the support run complete.

## Prefer another method?

Use your provider's official messaging API where practical, or implement a
browser-control adapter for a communication platform you already use:

- Slack/Teams or another supplier portal in an authenticated browser profile.
- An approved business-messaging API/webhook with its own secrets and permissions.
- A verified supplier email thread, using the same guarded Gmail send route.

Set `warehouse.method`, `url`, `allowed_hosts`, `browser_adapter` and private
recipient/channel settings to match, then replace the **communication adapter**,
not the business-action/duplicate-send guards. A different provider's API,
channel ID or browser selectors are not included merely by selecting its name.
Use its official docs and normal authentication; keep all credentials private.

## Adapter contract (any platform)

- Verify the configured account, approved origin and exact recipient/group.
- Completely read the required history, including pagination/lazy loading, and
  reconcile existing instructions for that exact order before sending.
- Refuse drafts, security holds, ambiguous targets and incomplete history.
- Persist the exact intended instruction and idempotent action identity before
  sending. Send once; recover uncertain outcomes by reading history, not resending.
- Preserve current customer intent, product allocation and confirmed full address.
- Read back the actual outgoing message and platform's acceptance evidence;
  journal it privately. Wait for explicit dispatch/tracking proof before saying
  the shipment was dispatched.
- Reply to the original supplier question when the workflow requires threading.
- Close and verify only task-owned browser tabs on success, failure and recovery.

A required chat history/recipient/send-evidence check that cannot complete is a
failed workflow step, not permission for a partial-success scan or a generic
“message sent” customer confirmation.
