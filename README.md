# Support Email Skill

A configurable customer-support skill for Gmail and Shopify. Includes the
workflow scripts, transaction journals, duplicate-action guards and synthetic
regression tests, without a merchant's credentials, customer history or branding.

The [writing and reply-quality guide](references/writing-guide.md) retains the
warm, sympathetic, concise support style and final draft checks. Tailor the
business identity, locale and policies, not the factual or action-verification
safeguards.

**Gmail API is the recommended email connection.** Use Shopify Admin API for
unattended script access, or the official Shopify connector inside Claude for
interactive order context. Connector credentials are not Python API credentials.

## Start here

```bash
git clone https://github.com/0xCyda/support-email-skill-public.git
cd support-email-skill-public
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python scripts/support.py init --support-email support@your-domain.example --timezone UTC
```

1. Tailor `config/support.local.json` and `config/policy.local.md`. They are ignored
   by Git. Replace example domains, identity, order prefix and policy TODOs.
   Follow the [customization checklist](references/customization.md) before enabling a specialist handler.
2. [Connect Gmail](references/gmail.md). User OAuth works for consumer Gmail and
   Google Workspace; domain-delegated service accounts are optional for Workspace.
3. [Connect Shopify API](references/shopify.md), or use the
   [official Claude connector](references/claude.md).
   If you use warehouse messaging, also configure
   [WhatsApp Web or another communication channel](references/warehouse.md).
4. Run `python scripts/support.py doctor`, then `python scripts/support.py scan`.
   Both are read-only. Scan writes a complete private snapshot in `.local/`.
5. Load [SKILL.md](SKILL.md) in your agent. Review every candidate and record its
   disposition. [Setup](references/setup.md) covers skill installation and checks.

**Fresh installs do not send emails, change orders, issue refunds, contact a
warehouse, delete mail or enable schedules.** The setup CLI does not implement an
LLM or silently enable autonomous actions. Your agent performs support reasoning;
the retained scripts provide reviewed, opt-in execution paths.

## Full scans at 3, 6, 9 and 12

Defaults are **00:00, 03:00, 06:00, 09:00, 12:00, 15:00, 18:00 and 21:00** in the
timezone you configure. That is 12, 3, 6 and 9, AM and PM.

```bash
python scripts/support.py schedule --format agent
```

This prints a disabled schedule template for your agent scheduler, not a live
installation. It references [the full-scan contract](config/scheduled-scan.md).
Plain cron output is also available, but only acquires the mailbox; an agent still
needs to review and action it.

- All Inbox and Spam pages, including read mail, and every candidate's full thread.
- No unread-only shortcut, rolling time-window replacement, first-page scan,
  max-thread cap or time-budget truncation.
- Failed reads, non-advancing pagination, overlapping runs and unstable mailbox
  acquisition fail visibly. They never publish a partial snapshot as complete.
- Acquisition is not completion. The finalisation gate requires a disposition
  and evidence for **every** candidate. Holds remain holds, not successful actions.

## What is included

- [Portable setup and full-scan CLI](scripts/support.py).
- [Retained support scripts and tests](workspace/STORE/SYSTEMS/email): inbox
  handling, drafts, content safety, order changes, refunds, returns, warehouse
  handoffs, tracking and optional review/campaign workflows.
- Shopify lookup and token helpers, optional carrier, browser and invoice tools.
- [Source inventory](scripts/source-inventory.json) and
  [legacy adapter instructions](references/legacy-scripts.md).

The specialist scripts retain example product/variant and remedy algorithms.
They are **not universal store policies**. Review their sample product assumptions,
sizes, prices, promotion allocations and cutoffs before enabling a live profile.
Optional Browser Harness/WhatsApp, carrier, PDF and marketing integrations are
not required for the default Gmail/API path and are not automatically provisioned.

## Verify locally without accounts

```bash
python scripts/verify-public.py
python -m unittest discover -s tests -v
python scripts/test-retained.py
```

Verification uses synthetic services and isolated state. It does not contact
customers, connect your store or schedule work. See [Security](SECURITY.md) before
publishing your own fork. Code is [MIT licensed](LICENSE).
