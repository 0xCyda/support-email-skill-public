# Operations, evidence and recovery

## Full review completion

`scan` writes private `.local/scan.json` and `.local/status.json`. A complete
acquisition has `acquisition_complete_review_required`; it is not a completed
support run. Read all entries in `threads` and bind decisions to the snapshot:

```json
{
  "run_id": "COPY_THE_CURRENT_RUN_ID",
  "snapshot_sha256": "COPY_THE_CURRENT_SNAPSHOT_HASH",
  "threads": {
    "EXACT_THREAD_ID": {
      "disposition": "owner_review",
      "evidence": "Exact unresolved decision and why no action was taken"
    }
  }
}
```

Save privately as `.local/decisions.json`, including **every** candidate ID, then:

```bash
python scripts/support.py finalize --decisions .local/decisions.json
```

Allowed dispositions: `actioned`, `waiting_customer`, `waiting_warehouse`,
`owner_review`, `security_hold`, `not_support`. Evidence must cite verified action
IDs/Sent copies or the exact reason for a hold. These are classification records,
not a proof engine for the content of arbitrary text; the agent must verify the
actual evidence before writing them. Missing/extra IDs, a stale or modified
snapshot, failed acquisition or empty evidence prevents finalisation.

If warehouse messaging is enabled or Shopify uses Claude connector mode, the
snapshot also lists `required_integrations`. Decisions must include an
`integrations` object with `warehouse` and/or `shopify_claude` as applicable, each
with `status: "verified"` and concrete verification `evidence`. The finaliser
rejects a missing required integration. Do not claim verification for an
incomplete chat history, wrong store, unverified send or missing tool access.

`review_complete` means the snapshot's whole candidate set was reviewed. It does
not mean every customer issue is resolved. Report unresolved and failed action
counts separately. Re-read current thread/draft state before a live action; new
inbound can supersede a snapshot's instruction.

## Guarded actions

- Plan and execute separately; use an identity bound to the actual business
  action, not template wording. Persist intent before sending or paying.
- Verify recipients, order, currency, allocation, policy, fulfilment and latest
  intent. A send-as alias must already be authorized in Gmail.
- Reconcile Sent/payment/warehouse evidence after an uncertain write. Retry
  read-only failures within a bounded retry budget; never blindly retry writes.
- Keep journals outside Git and securely back them up. Restoring source is not
  restoring transaction state. Never delete a journal to “unstick” a transaction.
- Preserve human drafts and security/SOS holds. Do not archive a newer inbound
  reply just because an older response was sent successfully.
- Browser cleanup closes exact task-owned targets, verifies disappearance and
  preserves unsaved work. Navigating to `about:blank` does not close a tab.

## Scope and failure

Every public scheduled run covers full Inbox and Spam. Additional queues can be
added to `gmail.scan_queries`, but cannot replace those two full scopes. No
implicit 7/30-day mail filter or unread-only filter is used by the scanner.
Carrier/order eligibility windows for a distinct courtesy workflow are not
permission to truncate support Inbox coverage.

If a scan fails, `.local/status.json` says `failed`. A previous `scan.json` may
still exist for audit/recovery; do not process it as the new run. Retry a complete
scan after fixing the fault, preserving already-verified action evidence. If an
agent's required warehouse/action review cannot finish, record a failed run,
not a “partial success.” The Python acquisition snapshot alone makes no claim
that optional warehouse/carrier integrations have been reviewed.
