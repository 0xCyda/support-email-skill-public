# Scheduled full support scan

Run at 12, 3, 6 and 9, AM and PM, in the configured IANA timezone:
`0 0,3,6,9,12,15,18,21 * * *`. Schedule templates are disabled until installed
and enabled by this deployment's owner. Use one job, not overlapping duplicates.

1. Read SKILL.md, private config and the configured support policy. Use the
   installed checkout path; do not assume another person's workspace or account.
2. Run the full scanner. It must enumerate **all Inbox and Spam pages**, including
   read threads, fetch every full conversation, and finish stable acquisition.
   Include any extra configured support queues in addition to these scopes.
   A search estimate, first page, unread-only list, limited recent window or
   convenience sample is not complete coverage.
3. Review the complete candidate set. Read current authored intent, thread/Sent
   context, active drafts and applicable holds. Verify exact order/policy facts
   through your configured Shopify API or verified Claude connector. Review every
   candidate, including genuine customer mail recovered from Spam. Never clear a
   Spam batch that was not entirely reviewed.
4. Perform only actions authorized by the local policy and current owner
   instructions, using the applicable guarded scripts. Preserve drafts, ledgers,
   prior payments, security holds and uncertain sends. Verify saved outcomes;
   never repeat an unknown action merely to get a clean result.
5. Record one disposition per candidate with verified action evidence or the
   exact reason for a customer/warehouse wait, owner decision or security hold.
   No “skipped”, “out of time”, “first N only” or placeholder done records.
   Use the complete finalisation gate in references/operations.md.
6. Close and verify only task-owned browser tabs, even on failure. Keep other
   work and unsaved human drafts intact.

**No partial-success scans.** A failed API read, omitted required integration,
unreviewed candidate, incomplete pagination or interrupted run is a failure and
must not be reported as completed. Preserve any actions already verified so a
full retry can reconcile them without duplicates. Do not restart from empty
journals or just scan the remaining subset. Report the exact blocker without
customer PII. A hold is accounted-for but unresolved; report its count honestly.

The private scan snapshot is a point-in-time acquisition, not a claim to have
read mail arriving after it. At final review, check for newer messages/drafts
before each action; obtain a new full scan if context has changed materially.
Do not abbreviate coverage to meet an agent time limit; configure adequate
runtime or fail visibly and retry the whole scope.

Automatic reminder emails, marketing and review requests are not part of this
job. Customer replies received later remain ordinary support work.
