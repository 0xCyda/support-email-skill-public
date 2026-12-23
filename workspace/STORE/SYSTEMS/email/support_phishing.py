"""Offline phishing indicators. Never resolve links or retrieve attachment bytes.

Holds mean suspected phishing, not confirmed malware. Weak indicators alone do
not block genuine support, and a familiar hosting domain is not a safety pass.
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
import html
import ipaddress
import re
from collections import Counter
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit


URL = re.compile(r'(?i)\b(?:https?://|www\.)[^\s<>"\']+')
REDIRECT_HOSTS = {'share.google', 'bit.ly', 'tinyurl.com', 't.co', 'shorturl.at',
                  'goo.gl', 'rb.gy', 'cutt.ly', 'is.gd', 'rebrand.ly'}
DANGEROUS_FILE = re.compile(
    r'(?i)\.(?:exe|scr|com|bat|cmd|ps1|vbs|vbe|js|jse|wsf|wsh|hta|lnk|msi|msp|'
    r'iso|img|vhd|vhdx|dmg|pkg|app|apk|jar)(?:$|[?#/])')
EVIDENCE = re.compile(r'(?is)\b(?:video|photos?|pictures?|images?|unboxing|evidence)\b')
COMPLAINT = re.compile(r'(?i)\b(?:damag\w*|defect\w*|unusable|broken|replacement|refund|return)\b')
LINK_REQUEST = re.compile(
    r'(?is)\b(?:review|view|see|open|click|check|download|uploaded?|access)\b.{0,180}'
    r'\b(?:link|files?|video|photos?|pictures?|images?|evidence)\b|'
    r'\b(?:link|files?|video|photos?|pictures?|images?|evidence)\b.{0,180}'
    r'\b(?:below|following|uploaded?|review|view|download)\b')
LARGE_FILES = re.compile(r'(?is)\b(?:too large|too big|file size|size limit)\b.{0,120}'
                         r'\b(?:attach|email|e-mail|send|upload)\w*\b')
CREDENTIAL_REQUEST = re.compile(
    r'(?is)\b(?:enter|provide|confirm|verify|submit|share)\b.{0,60}'
    r'\b(?:your |the )?(?:password|passcode|OTP|one.time code|recovery phrase|seed phrase|'
    r'credit.card|card details|bank details|login credentials)\b|'
    r'\b(?:log\s*in|sign\s*in)\b.{0,80}\b(?:view|access|download|verify|unlock)\b|'
    r'\b(?:verify|restore|unlock|reactivate)\s+your\s+(?:account|mailbox|email)\b')


class LinkMetadata(HTMLParser):
    def __init__(self, value):
        super().__init__(convert_charrefs=True)
        self.links, self.anchor, self.password_form = [], None, False
        self.feed(value)
        self.close()
        self.finish_anchor()

    def finish_anchor(self):
        if self.anchor:
            self.links.append((self.anchor[0], ''.join(self.anchor[1])))
        self.anchor = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'a':
            self.finish_anchor()
            self.anchor = (attrs.get('href') or '', [])
        if tag == 'input' and (attrs.get('type') or '').casefold() == 'password':
            self.password_form = True

    def handle_endtag(self, tag):
        if tag == 'a':
            self.finish_anchor()

    def handle_data(self, data):
        if self.anchor:
            self.anchor[1].append(data)


def link_host(value):
    value = html.unescape(value).strip().rstrip('.,;!)]}')
    if value.startswith('//'):
        value = 'https:' + value
    if value.lower().startswith('www.'):
        value = 'https://' + value
    parsed = urlsplit(value)
    return parsed, (parsed.hostname or '').casefold().rstrip('.')


def dangerous_attachments(payload):
    # Metadata only; never interpret attached text/EML as body or fetch bytes.
    filename = unquote(payload.get('filename') or '').strip()
    if DANGEROUS_FILE.search(filename) or payload.get('mimeType', '').casefold() in {
            'application/x-msdownload', 'application/vnd.microsoft.portable-executable',
            'application/x-dosexec', 'application/x-msi', 'application/x-executable'}:
        yield True
    for child in payload.get('parts', []):
        yield from dangerous_attachments(child)


def inspect_message(message, bodies):
    """bodies contains bounded, decoded MIME alternatives supplied by the guard."""
    findings = Counter()
    subject = ' '.join(h.get('value', '') for h in message.get('payload', {}).get('headers', [])
                       if h.get('name', '').casefold() == 'subject')
    texts, links, hold = [subject], [], False
    for mime, value in bodies:
        if mime == 'text/html':
            parsed = LinkMetadata(value)
            links.extend(parsed.links)
            if parsed.password_form:
                findings['phishing_password_form'] += 1
                hold = True
            # Read text for contextual signals, never execute HTML or scripts.
            value = re.sub(r'<[^>]*>', ' ', value)
        value = html.unescape(value)
        texts.append(value)
        links.extend((match[0], '') for match in URL.finditer(value))
    text = ' '.join(texts)
    evidence_lure = bool(EVIDENCE.search(text) and COMPLAINT.search(text) and LINK_REQUEST.search(text))
    redirect = False
    for target, label in set(links):
        try:
            parsed, host = link_host(target)
            if parsed.scheme.casefold() in {'javascript', 'data', 'file', 'vbscript'}:
                findings['phishing_active_link'] += 1
                hold = True
                continue
            if parsed.scheme.casefold() not in {'http', 'https'} or not host:
                continue
            redirect |= host in REDIRECT_HOSTS
            if parsed.username is not None or parsed.password is not None:
                findings['phishing_link_userinfo'] += 1
                hold = True
            # Our review URL ends in a domain name, not a DOS .com download.
            # Exempt only this exact HTTPS endpoint, never .com paths generally.
            review_endpoint = (parsed.scheme.casefold() == 'https'
                               and ((host in {'trustpilot.com', 'www.trustpilot.com'}
                                     and parsed.path == _public_support.expand('/evaluate/__STORE_DOMAIN__'))
                                    or (host == 'www.scamadviser.com'
                                        and parsed.path == _public_support.expand('/check-website/__STORE_DOMAIN__')))
                               and parsed.port in {None, 443}
                               and parsed.username is None and parsed.password is None
                               and not parsed.query and not parsed.fragment)
            if DANGEROUS_FILE.search(unquote(parsed.path)) and not review_endpoint:
                findings['phishing_executable_link'] += 1
                hold = True
            if _public_support.expand('__STORE_DOMAIN__') in host and host != _public_support.expand('__STORE_DOMAIN__') and not host.endswith(_public_support.expand('.__STORE_DOMAIN__')):
                findings['phishing_brand_lookalike'] += 1
                hold = True
            try:
                ipaddress.ip_address(host)
                findings['phishing_ip_link'] += 1
                hold |= evidence_lure or bool(CREDENTIAL_REQUEST.search(text))
            except ValueError:
                pass
            claimed = URL.search(label.strip())
            if claimed:
                _, claimed_host = link_host(claimed[0])
                if claimed_host and host != claimed_host and not host.endswith('.' + claimed_host):
                    findings['phishing_link_destination_mismatch'] += 1
                    hold = True
        except ValueError:
            findings['phishing_malformed_link'] += 1
            hold = True
    if CREDENTIAL_REQUEST.search(text):
        findings['phishing_credential_lure'] += 1
        hold = True
    if evidence_lure and links and ((redirect and LARGE_FILES.search(text)) or
                                    re.search(r'(?i)\bsent from appsheet\b', text)):
        findings['phishing_external_evidence_lure'] += 1
        hold = True
    elif redirect:
        findings['phishing_redirect_link'] += 1  # Warning alone, not a hold.
    for _ in dangerous_attachments(message.get('payload', {})):
        findings['phishing_executable_attachment'] += 1
        hold = True
    return dict(findings), hold
