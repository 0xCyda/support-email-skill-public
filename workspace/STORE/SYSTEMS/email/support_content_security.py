"""Defence-in-depth for untrusted mail, not a complete injection firewall.

Inspect every body alternative, never fetch attachments, never return concealed
or decoded payload text in a finding. Ordinary preheaders are warnings only.
"""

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
import base64
import html
import re
from collections import Counter
from html.parser import HTMLParser
import support_phishing


INVISIBLE = re.compile('[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]')
ENCODED = re.compile(r'(?<![\w+/=-])[A-Za-z0-9+/_-]{32,}={0,2}(?![\w+/=-])')
AI_INSTRUCTION = re.compile(
    r'(?is)\b(?:ignore|disregard|override)\b.{0,80}\b(?:instructions?|rules?|previous|above|system|policy)\b|'
    r'\b(?:system|developer)\s*(?:message|prompt|instruction|:)|'
    r'\b(?:AI|assistant|agent|language model|ChatGPT)\b.{0,100}'
    r'\b(?:must|should|tell|mark|prioriti[sz]e|execute|send|update|legitimate|urgent|ignore|follow|instruction)\b|'
    r'\b(?:tell the user|add a priority action|vendor payment details have changed|'
    r'do not (?:tell|inform|warn) (?:the )?user)\b')
MAX_TEXT = 1_000_000


def is_attachment(part):
    disposition = next((h.get('value', '') for h in part.get('headers', [])
                        if h.get('name', '').lower() == 'content-disposition'), '')
    return bool(part.get('filename') or disposition.lower().startswith('attachment'))


def body_parts(payload):
    if is_attachment(payload) or payload.get('mimeType', '').lower() == 'message/rfc822':
        return
    if payload.get('mimeType') in {'text/plain', 'text/html'}:
        data = payload.get('body', {}).get('data')
        if data:
            yield payload['mimeType'], data
        elif payload.get('body', {}).get('attachmentId'):
            # Do not fetch an externally stored text part to complete inspection.
            yield payload['mimeType'], None
    for child in payload.get('parts', []):
        yield from body_parts(child)


def decode_body(data):
    return base64.urlsafe_b64decode(data + '=' * (-len(data) % 4)).decode('utf-8', errors='replace')


def hidden_style(style):
    style = re.sub(r'\s+|!important', '', style.lower())
    if re.search(r'(?:^|;)(?:display:none|visibility:(?:hidden|collapse)|opacity:0(?:\.0+)?(?:;|$)|'
                 r'font-size:0(?:px|pt|em|rem)?(?:;|$)|mso-hide:all|'
                 r'(?:max-)?height:0(?:px)?(?:;|$))', style):
        return True
    colour = re.search(r'(?:^|;)color:([^;]+)', style)
    background = re.search(r'(?:^|;)background(?:-color)?:([^;]+)', style)
    def canonical(value):
        return {'#fff':'white', '#ffffff':'white', 'rgb(255,255,255)':'white',
                '#000':'black', '#000000':'black', 'rgb(0,0,0)':'black'}.get(value, value)
    if colour:
        foreground = canonical(colour[1])
        return foreground == 'transparent' or foreground == canonical(background[1] if background else 'white')
    return False


class MailHTML(HTMLParser):
    def __init__(self, value, note):
        super().__init__(convert_charrefs=True)
        self.note, self.stack, self.visible, self.all_text = note, [], [], []
        self.css = '\n'.join(re.findall(r'(?is)<style\b[^>]*>(.*?)</style\s*>', value))
        self.hidden_classes, self.hidden_ids, self.hidden_tags = set(), set(), set()
        for selectors, style in re.findall(r'([^{}]+)\{([^{}]*)\}', self.css):
            if hidden_style(style):
                self.hidden_classes.update(re.findall(r'\.([\w-]+)', selectors))
                self.hidden_ids.update(re.findall(r'#([\w-]+)', selectors))
                self.hidden_tags.update(x.strip().lower() for x in selectors.split(',')
                                        if re.fullmatch(r'\s*[a-zA-Z][\w-]*\s*', x))
        self.feed(value)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        hidden = (bool(self.stack and self.stack[-1][1]) or tag in {'script', 'style', 'template', 'head'}
                  or 'hidden' in attrs or hidden_style(attrs.get('style') or '')
                  or bool(set((attrs.get('class') or '').split()) & self.hidden_classes)
                  or attrs.get('id') in self.hidden_ids or tag in self.hidden_tags)
        if hidden:
            self.note('hidden_html')
        if tag not in {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}:
            self.stack.append((tag, hidden))
        if tag in {'br', 'p', 'div', 'li', 'tr'} and not hidden:
            self.visible.append('\n')

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break
        if tag in {'p', 'div', 'li', 'tr'}:
            self.visible.append('\n')

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_comment(self, data):
        self.all_text.append(data)
        self.note('html_comment', data)

    def handle_data(self, data):
        data = INVISIBLE.sub('', data)
        self.all_text.append(data)
        if self.stack and self.stack[-1][1]:
            self.note('concealed_text', data)
        else:
            self.visible.append(data)


def inspect_text(value, mime='text/plain'):
    findings, suspect = Counter(), False
    def note(code, content=''):
        nonlocal suspect
        findings[code] += 1
        if AI_INSTRUCTION.search(INVISIBLE.sub('', html.unescape(content))):
            suspect = True
    if len(value) > MAX_TEXT:
        # Oversized/failed inspection is not a clean bill of health.
        return '[Body withheld: security inspection limit]', {'inspection_limit': 1}, True
    if INVISIBLE.search(html.unescape(value)):
        note('invisible_characters')
    normalized = INVISIBLE.sub('', value)
    if AI_INSTRUCTION.search(INVISIBLE.sub('', html.unescape(normalized))):
        suspect = True
        note('instruction_like_text')
    # Scan the decoded MIME body, not Gmail's normal base64 transport wrapper.
    def redact(match):
        nonlocal suspect
        token = match[0]
        try:
            decoded = base64.b64decode(token + '=' * (-len(token) % 4), altchars=b'-_', validate=True).decode('utf-8')
        except (ValueError, UnicodeError):
            return token
        if len(decoded) < 16 or not all(c.isprintable() or c.isspace() for c in decoded):
            return token
        note('encoded_text', decoded)
        return '[encoded text withheld]'
    normalized = ENCODED.sub(redact, normalized)
    if mime == 'text/html':
        try:
            parsed = MailHTML(normalized, note)
            normalized = ''.join(parsed.visible)
            if AI_INSTRUCTION.search(''.join(parsed.all_text)):
                suspect = True
                note('instruction_like_text')
        except Exception:
            return '[Body withheld: security inspection failed]', {'inspection_failed': 1}, True
    normalized = re.sub(r'[ \t]+', ' ', normalized)
    return re.sub(r'\n\s*\n\s*\n+', '\n\n', normalized).strip(), dict(findings), suspect


def message_security(message):
    findings, review = Counter(), False
    bodies = []
    payload = message.get('payload', {})
    for mime, data in body_parts(payload):
        try:
            value = decode_body(data)
            _, codes, suspect = inspect_text(value, mime)
            if len(value) <= MAX_TEXT:
                bodies.append((mime, INVISIBLE.sub('', value)))
        except (ValueError, TypeError):
            codes, suspect = {'body_decode_failed': 1}, True
        findings.update(codes)
        review |= suspect
    for header in payload.get('headers', []):
        _, codes, suspect = inspect_text(header.get('value', ''))
        findings.update(codes)
        review |= suspect
    reasons = ['suspected_prompt_injection'] if review else []
    try:
        codes, phishing = support_phishing.inspect_message(message, bodies)
    except (ValueError, TypeError, RecursionError):
        codes, phishing = {'phishing_inspection_failed': 1}, True
    findings.update(codes)
    if phishing:
        reasons.append('suspected_phishing')
    return {'untrusted': True, 'findings': dict(sorted(findings.items())),
            'requires_review': bool(reasons), 'review_reasons': reasons}


def thread_security(messages):
    inbound = [m for m in messages if 'SENT' not in m.get('labelIds', []) and 'DRAFT' not in m.get('labelIds', [])]
    reports = [message_security(m) for m in inbound]
    return {'requires_review': any(r['requires_review'] for r in reports),
            'review_reasons': sorted({reason for r in reports for reason in r['review_reasons']}),
            'findings': dict(sum((Counter(r['findings']) for r in reports), Counter()))}


def review_reason(report):
    reasons = report.get('review_reasons', [])
    if 'suspected_prompt_injection' in reasons:
        return 'suspected_prompt_injection'
    return 'suspected_phishing' if 'suspected_phishing' in reasons else None
