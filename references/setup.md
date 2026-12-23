# Setup and installation

Requires Python 3.11+, pip and Linux, macOS or WSL (`fcntl` locks). Optional
JavaScript/browser adapters need Node 20+ and the separately installed browser
runtime. Native Windows users should run the Python workflow in WSL. No paid LLM
API or particular agent host is required by the setup CLI.

## 1. Create your private configuration

Follow the README's clone/venv commands, then:

```bash
python scripts/support.py init --support-email support@your-domain.example --timezone Europe/London
```

Set your business identity, authenticated Gmail primary mailbox, support alias,
Shopify store, timezone and order prefix in `config/support.local.json`. If you
use an alias, `gmail.expected_account` is the **primary account**, while
`support_email` is the verified send-as alias. Complete `config/policy.local.md`
using your published policy and approved internal rules, not sample fixtures.
`SUPPORT_CONFIG` can point to a private JSON file outside this checkout.

Keep the [writing and reply-quality guide](writing-guide.md) as the default.
Tailor your locale, support name and brand voice while retaining its final
factual, relevance and action-verification checks before every reply.

## 2. Connect accounts

- [Gmail](gmail.md): desktop user OAuth is the recommended starting point.
- [Shopify API](shopify.md): required for unattended order access and script
  execution. Start with read scopes.
- [Claude Shopify connector](claude.md): an interactive alternative for verified
  store/order reads, not a credential bridge to the Python scripts.
- [WhatsApp Web / another warehouse communication channel](warehouse.md):
  optional browser-controlled warehouse handoffs. Sign in yourself, select the
  exact approved chat/channel, and test read-only before enabling sends.

The CLI does not read `.env` automatically. Use a secret manager/environment
injection or private `.secrets/` files; see `.env.example`. Do not paste tokens
into shell arguments. Restrict permissions (`700` secrets directory, `600` files).

## 3. Install the skill in your agent

- **Claude:** use the custom-skills upload flow if available, packaging SKILL.md
  and references as that interface requires, or attach this skill and policy to
  your project instructions. Claude web alone does not run local Python; use a
  local tool-capable environment for scripts and scheduled automation.
- **Codex/local agents:** register this checkout's `SKILL.md` as a local skill,
  or symlink this checkout as `support-email` under the agent's skills directory.
- **OpenClaw:** register/import this as a skill in your installation. Use its
  documented skill/scheduler interface rather than copying another host's paths.

Run scripts from **this checkout** with its venv. Do not install a copy over an
existing live workflow or replace a live send/refund journal.

## 4. Read-only acceptance

```bash
python scripts/verify-public.py
python -m unittest discover -s tests -v
python scripts/test-retained.py
python scripts/support.py doctor
python scripts/support.py scan
```

The first three use no accounts. The latter two authenticate and perform reads.
`scan` creates `.local/scan.json` containing private full-thread data. It reports
`acquisition_complete_review_required`, not “emails actioned.” The skill's agent
must review all candidates and use the finalisation gate in operations.md.

## 5. Enable only your approved actions and schedule

Review the optional scripts first. With your own policy approval, opt into a
legacy profile and only the action permissions you need. There is no automatic
conversion from “setup completed” to permission to send, delete or refund.

Generate the disabled agent schedule:

```bash
python scripts/support.py schedule --format agent
```

Have your scheduler install one copy, set the configured timezone, load
`config/scheduled-scan.md`, and enable only after a successful full reviewed run.
Do not enable review campaigns or follow-up reminders with the Inbox schedule.
Plain cron (`--format cron`) performs acquisition only. `CRON_TZ` is not portable
across every cron implementation; verify support or use a timezone-aware agent
scheduler. No scheduler on this machine is changed by these commands.
