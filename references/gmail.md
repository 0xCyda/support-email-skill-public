# Gmail API setup (recommended)

Gmail provides thread history, Sent copies, drafts and labels in one API. A
consumer Gmail account or Google Workspace mailbox can use **user OAuth**.
This package does not require a service-account key or domain delegation.

## User OAuth

1. Create your own Google Cloud project and enable the Gmail API.
2. Configure Google Auth Platform branding, audience and scopes. For an External
   app in testing, add the actual mailbox as a test user. Internal audience is
   available only to eligible Workspace organizations.
3. Create an OAuth client of type **Desktop app**. Download its JSON to
   `.secrets/gmail-client.json` in this checkout. Do not commit or share it.
4. Keep the default `gmail.readonly` scope for initial scanning and drafting
   outside Gmail. Run:

   ```bash
   python scripts/support.py gmail-auth
   python scripts/support.py doctor
   ```

   Sign in on the local browser and approve the requested access. The token is
   saved with private permissions in `.secrets/gmail-token.json`. The helper
   verifies `gmail.expected_account` before accepting the connection.

5. For reviewed live Gmail draft/send/filing workflows, set
   `gmail.scopes` to `https://www.googleapis.com/auth/gmail.modify` and re-run
   authorization. That scope covers reading, draft/send and label modifications,
   but not permanent deletion. `gmail.send` alone cannot perform complete scans
   or Sent verification. Scope permission is not business permission to send.

The retained Inbox sender requests readonly/modify/send explicitly; when using
that adapter, authorize all three listed scopes or align its scope list with
your granted modify scope after review. Never request the full mail scope just
to bypass a missing permission.

On a remote server, authorize on a trusted local machine and securely transfer
the token to that server, or use a properly secured localhost tunnel for the
Desktop OAuth callback. `--no-browser` is for such a tunnel, not a deprecated
copy/paste authorization-code flow. Don't expose the callback publicly.

A testing external OAuth app can receive short-lived refresh tokens. Before
unattended use, review Google's production publishing and verification rules.
Publishing this source code does not publish or verify your Google OAuth app.
Restricted Gmail scopes may require verification and other controls depending
on distribution and how data is stored or transmitted.

## Optional Workspace domain delegation

Only use this if you administer the Workspace domain and deliberately need
unattended delegation. Create your own service account, enable domain-wide
delegation, and have a super administrator grant its client ID only the required
Gmail scopes in Admin Console's API controls. Store its key privately as
`.secrets/gmail-service-account.json`, set `gmail.auth` to `service_account`,
and set `gmail.expected_account` to the mailbox to impersonate.

This does not work as domain delegation for a personal `@gmail.com` account.
Do not reuse somebody else's key or introduce organization-wide access for a
single-mailbox setup that user OAuth already covers.

## Sources

- [Google's Python quickstart](https://developers.google.com/workspace/gmail/api/quickstart/python)
- [Gmail scopes and verification](https://developers.google.com/workspace/gmail/api/auth/scopes)
- [Thread listing and page tokens](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.threads/list)
- [OAuth for installed applications](https://developers.google.com/identity/protocols/oauth2/native-app)
