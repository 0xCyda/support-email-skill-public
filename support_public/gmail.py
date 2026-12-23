"""Gmail read acquisition. All pages, full threads, no automatic mutations."""
from public_support import gmail_credentials, settings


def service():
    from googleapiclient.discovery import build
    config = settings(required=True)
    scopes = config['gmail']['scopes']
    client = build('gmail', 'v1', credentials=gmail_credentials(scopes), cache_discovery=False)
    profile = client.users().getProfile(userId='me').execute(num_retries=2)
    if profile.get('emailAddress', '').casefold() != config['gmail']['expected_account'].casefold():
        raise RuntimeError('Wrong Gmail account; expected_account must be the authenticated primary mailbox')
    return client


def list_all(client, query):
    """The Gmail resultSizeEstimate is not evidence of complete coverage."""
    result, token, seen_tokens = set(), None, set()
    while True:
        kwargs = dict(userId='me', q=query, includeSpamTrash=True, maxResults=500)
        if token:
            kwargs['pageToken'] = token
        page = client.users().threads().list(**kwargs).execute(num_retries=2)
        if not isinstance(page, dict) or not isinstance(page.get('threads', []), list):
            raise RuntimeError('Unreadable Gmail page; scan failed')
        for thread in page.get('threads', []):
            if not isinstance(thread, dict) or not thread.get('id'):
                raise RuntimeError('Gmail returned an unidentifiable thread; scan failed')
            result.add(thread['id'])
        token = page.get('nextPageToken')
        if not token:
            return result
        if not isinstance(token, str) or token in seen_tokens:
            raise RuntimeError('Gmail pagination did not advance; scan failed')
        seen_tokens.add(token)


def fetch_thread(client, thread_id):
    thread = client.users().threads().get(userId='me', id=thread_id, format='full').execute(num_retries=2)
    if thread.get('id') != thread_id or not thread.get('messages'):
        raise RuntimeError('A candidate thread could not be fully read; scan failed')
    for message in thread['messages']:
        if not message.get('id') or not isinstance(message.get('payload'), dict):
            raise RuntimeError('Unreadable Gmail message; scan failed')
    return thread
