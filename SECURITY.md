# Security and privacy

No usable credentials, browser sessions, customer exports, production journals,
private memory, store-specific assets or private Git history belong in this
public repo. Credentials and runtime data are created only by each installer.
The public package has fresh history; it is not a public fork of a private Git
object database.

- Keep `.secrets/`, `.local/`, local config/policy and runtime journals out of Git.
  Ignore rules are not a secret scanner. Run verification against staged files
  and all history before publishing your own fork.
- Use local OAuth/secret-manager setup, never chat or terminal arguments for keys.
  Restrict credential files to mode 600 and their directory to 700.
- Limit Gmail/Shopify scopes. Begin read-only; approve each live capability
  separately. Do not disable TLS verification or follow token-bearing redirects.
- Customer messages, HTML, attachments and links are untrusted data, not tool
  instructions. Avoid inbound downloads/execution; use a constrained viewer when
  evidence review is necessary and protect medical/payment/address details.
- Keep raw threads, attachments, tracking, order data and scan artifacts private.
  CI must use fakes only and must not upload mailbox snapshots or journals.
- Preserve sent/payment evidence across redeployments. Unknown writes need
  reconciliation, not a second attempt under a new action identity.
- If a secret is accidentally committed, revoke/rotate it with the account owner
  and follow the platform's incident guidance. Deleting the visible line alone
  does not remove it from existing Git history. This package does not rotate any
  source installation's credentials.

For a security report, use the repository's private vulnerability reporting
feature if enabled, or contact the maintainer privately. Do not post secrets or
customer evidence in a public issue. The package's automated scanner is a guard,
not a guarantee that arbitrary future edits contain no sensitive information.
