"""Owner-labelled SOS conversations are outside automated support authority."""

# Public package bootstrap: resolves paths from this checkout, not a private host.
import sys as _public_sys
from pathlib import Path as _PublicPath
for _public_parent in _PublicPath(__file__).resolve().parents:
    if (_public_parent / 'public_support.py').is_file():
        _public_sys.path.insert(0, str(_public_parent))
        break
import public_support as _public_support
if __name__ == '__main__':
    _public_support.require_legacy_profile()
import support_content_security
from email.utils import parseaddr


class UnsafeMailContentError(RuntimeError):
    pass


class AttachmentDownloadBlocked(RuntimeError):
    pass


class ProtectedThreadError(RuntimeError):
    pass


def raw_service(service):
    return service.raw if isinstance(service, ProtectedGmail) else service


def sos_label_ids(service):
    labels = raw_service(service).users().labels().list(userId='me').execute().get('labels', [])
    return {label['id'] for label in labels if label.get('name', '').casefold() == 'sos'}


def contains_sos(messages, label_ids):
    return any(set(message.get('labelIds', ())) & label_ids for message in messages)


def protected_thread_ids(service):
    result = set()
    for label_id in sos_label_ids(service):
        token = None
        while True:
            page = raw_service(service).users().threads().list(userId='me', labelIds=[label_id],
                maxResults=100, pageToken=token).execute()
            result.update(item['id'] for item in page.get('threads', []))
            token = page.get('nextPageToken')
            if not token:
                break
    return result


def assert_thread_unprotected(service, thread_id):
    ids = sos_label_ids(service)
    if ids:
        thread = raw_service(service).users().threads().get(userId='me', id=thread_id, format='minimal').execute()
        if contains_sos(thread.get('messages', []), ids):
            raise ProtectedThreadError('SOS thread is owner-managed; no automated action permitted')


class OwnerReviewRequired(RuntimeError):
    pass


def owner_brand_spam_disposal(messages, message_id, operation):
    """20 October owner rule: only trash standalone Meta/OpenAI-branded Spam.

    This is disposal authority, never sender authentication or send authority.
    SOS and other owner holds are checked independently and remain in force.
    """
    if operation != 'trash' or not message_id or len(messages) != 1:
        return False
    message = messages[0]
    labels = set(message.get('labelIds', ()))
    if (message.get('id') != message_id or 'SPAM' not in labels
            or labels.intersection({'INBOX', 'SENT', 'DRAFT', 'TRASH'})):
        return False
    headers = {h.get('name', '').lower(): h.get('value', '')
               for h in message.get('payload', {}).get('headers', [])}
    display_name, address = parseaddr(headers.get('from', ''))
    brand = display_name.strip().removesuffix('®').removesuffix('™').strip().casefold()
    return bool(address) and brand in {'meta', 'openai'}


def assert_thread_actionable(service, thread_id, operation=None, message_id=None):
    """Owner review blocks writes, not the reads needed to escalate/reconcile."""
    # The canonical Gmail factory always wraps the live service. Offline callers
    # may supply no API while testing a separately mocked context read.
    if isinstance(service, ProtectedGmail):
        assert_thread_unprotected(service, thread_id)
        messages = raw_service(service).users().threads().get(
            userId='me', id=thread_id, format='full').execute().get('messages', [])
        security = support_content_security.thread_security(messages)
        disposal = owner_brand_spam_disposal(messages, message_id, operation)
        if security['requires_review'] and not disposal:
            reason = support_content_security.review_reason(security)
            raise UnsafeMailContentError(f'Unsafe email content ({reason}); automated actions blocked for owner review')
        # Only an explicitly bound owner-decision workflow supplies this
        # callback. Ordinary services retain every existing review hold.
        if service.owner_authorizer and service.owner_authorizer(service, thread_id, operation):
            return
    import support_cases
    from support_runtime import action_id
    entry = support_cases.read()['cases'].get(action_id(thread_id), {})
    if entry.get('blocking_reason') == 'angry_refund':
        raise OwnerReviewRequired('Angry refund/cancellation case is reserved for Owner')
    reviewer = service.owner_reviewer if isinstance(service, ProtectedGmail) else None
    if reviewer:
        if reviewer(messages):
            raise OwnerReviewRequired('Angry refund/cancellation request requires Owner review')


class ProtectedRequest:
    def __init__(self, request, check):
        self.request, self.check = request, check

    def __getattr__(self, name):
        return getattr(self.request, name)

    def execute(self, *args, **kwargs):
        self.check()
        return self.request.execute(*args, **kwargs)


class ProtectedResource:
    mutations = {'send', 'create', 'update', 'delete', 'modify', 'batchModify',
                 'batchDelete', 'trash', 'untrash', 'insert', 'import_'}

    def __init__(self, resource, owner, kind='users'):
        self.resource, self.owner, self.kind = resource, owner, kind

    def __getattr__(self, name):
        if self.kind == 'messages' and name == 'attachments':
            raise AttachmentDownloadBlocked('Email attachment fetches are disabled; only customer receipt PDFs may be previewed in Gmail, without saving')
        method = getattr(self.resource, name)
        if self.kind == 'users' and name in {'messages', 'threads', 'drafts'}:
            return lambda *a, **k: ProtectedResource(method(*a, **k), self.owner, name)
        if self.kind in {'messages', 'threads', 'drafts'} and name in self.mutations:
            def guarded(*args, **kwargs):
                return ProtectedRequest(method(*args, **kwargs),
                                        lambda: self.check(kwargs, name))
            return guarded
        return method

    def check(self, arguments, operation=None):
        body = arguments.get('body', {})
        message = body.get('message', body)
        thread_ids = {message['threadId']} if message.get('threadId') else set()
        ids = body.get('ids', []) or ([arguments['id']] if arguments.get('id') else [])
        if self.kind == 'drafts' and body.get('id'):
            ids = [body['id']]
        api = self.owner.raw.users()
        for item_id in ids:
            if self.kind == 'threads':
                thread_ids.add(item_id)
            elif self.kind == 'drafts':
                saved = api.drafts().get(userId='me', id=item_id, format='minimal').execute()['message']
                thread_ids.add(saved['threadId'])
            else:
                saved = api.messages().get(userId='me', id=item_id, format='minimal').execute()
                thread_ids.add(saved['threadId'])
        for thread_id in thread_ids:
            message_id = arguments.get('id') if self.kind == 'messages' else None
            assert_thread_actionable(self.owner, thread_id, operation, message_id)


class ProtectedGmail:
    def __init__(self, service, owner_reviewer=None):
        self.raw = service
        self.owner_reviewer = owner_reviewer
        self.owner_authorizer = None

    def users(self, *args, **kwargs):
        return ProtectedResource(self.raw.users(*args, **kwargs), self)

    def __getattr__(self, name):
        return getattr(self.raw, name)

    def new_batch_http_request(self, *args, **kwargs):
        return ProtectedBatch(self.raw.new_batch_http_request(*args, **kwargs))


class ProtectedBatch:
    def __init__(self, batch):
        self.batch, self.checks = batch, []

    def __getattr__(self, name):
        return getattr(self.batch, name)

    def add(self, request, *args, **kwargs):
        if isinstance(request, ProtectedRequest):
            self.checks.append(request.check)
            request = request.request
        return self.batch.add(request, *args, **kwargs)

    def execute(self, *args, **kwargs):
        for check in self.checks:
            check()
        return self.batch.execute(*args, **kwargs)


def protect_service(service, owner_reviewer=None):
    return service if isinstance(service, ProtectedGmail) else ProtectedGmail(service, owner_reviewer)
