#!/usr/bin/env python3
"""
SOS (Source of Sources) Email Filter & Auto-Responder
- Reads SOS emails from __SUPPORT_EMAIL__
- Filters journalist queries using the deployment's own configured topics
- Archives irrelevant ones
- Drafts replies for relevant ones
- Reports actions to stdout (cron picks up for Discord)

No media sends or mailbox deletion are authorized by this public export.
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
import sys
import json
import base64
import re
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from google.oauth2 import service_account
from googleapiclient.discovery import build

SA_FILE = _public_support.expand('__SUPPORT_WORKSPACE__/STORE/API/GA4/.ga-service-account.json')
IMPERSONATE = _public_support.expand('__SUPPORT_EMAIL__')
SCOPES = ['https://www.googleapis.com/auth/gmail.modify']

# Relevance keywords - queries we can credibly respond to
RELEVANT_KEYWORDS = []  # Configure your own media keywords privately.

# Owner's bio for responses
OWNER_BIO = ""  # No business history or expertise claims are shipped.

def media_config():
    config = _public_support.settings().get('media', {})
    keywords = config.get('keywords')
    if (config.get('enabled') is not True or not isinstance(keywords, list)
            or not keywords or any(not isinstance(word, str) or not word.strip() for word in keywords)
            or not isinstance(config.get('response_template'), str)
            or not config['response_template'].strip()):
        raise RuntimeError('Media workflow needs your own enabled keyword list and approved response template')
    return config


def get_service():
    creds = _public_support.gmail_credentials(scopes=SCOPES)
    return build('gmail', 'v1', credentials=creds)

def get_sos_emails(service, max_results=20):
    """Find unread SOS emails from the last 48 hours."""
    query = 'from:(sourceofsources OR "source of sources" OR petershankman) is:unread newer_than:2d'
    try:
        results = service.users().messages().list(
            userId='me', q=query, maxResults=max_results
        ).execute()
        return results.get('messages', [])
    except Exception as e:
        print(f"Error listing emails: {e}")
        return []

def get_email_content(service, msg_id):
    """Extract subject, body, and reply-to from an email."""
    msg = service.users().messages().get(userId='me', id=msg_id, format='full').execute()
    headers = {h['name'].lower(): h['value'] for h in msg['payload']['headers']}
    
    subject = headers.get('subject', '')
    from_addr = headers.get('from', '')
    reply_to = headers.get('reply-to', from_addr)
    date = headers.get('date', '')
    
    # Extract body
    body = ''
    payload = msg['payload']
    
    if 'parts' in payload:
        for part in payload['parts']:
            if part['mimeType'] == 'text/plain' and 'data' in part.get('body', {}):
                body = base64.urlsafe_b64decode(part['body']['data']).decode('utf-8', errors='replace')
                break
        if not body:
            for part in payload['parts']:
                if part['mimeType'] == 'text/html' and 'data' in part.get('body', {}):
                    html = base64.urlsafe_b64decode(part['body']['data']).decode('utf-8', errors='replace')
                    # Strip HTML tags for matching
                    body = re.sub(r'<[^>]+>', ' ', html)
                    break
    elif payload.get('body', {}).get('data'):
        body = base64.urlsafe_b64decode(payload['body']['data']).decode('utf-8', errors='replace')
    
    return {
        'id': msg_id,
        'subject': subject,
        'from': from_addr,
        'reply_to': reply_to,
        'date': date,
        'body': body,
        'snippet': msg.get('snippet', '')
    }

def parse_queries(body):
    """Parse individual journalist queries from an SOS digest email."""
    queries = []
    # SOS sends digests with multiple queries separated by markers
    # Each query typically has: outlet name, query text, requirements, reply-to email
    
    # Split on common SOS query delimiters
    sections = re.split(r'(?:^|\n)(?:={3,}|-{3,}|_{3,}|\*{3,})', body)
    
    if len(sections) <= 1:
        # Try splitting on "Query:" or numbered patterns
        sections = re.split(r'\n(?:Query\s*\d*[:\.]|#\d+|\d+[\.\)])', body)
    
    if len(sections) <= 1:
        # Treat whole body as one query
        queries.append({
            'text': body,
            'reply_emails': extract_emails(body)
        })
    else:
        for section in sections:
            section = section.strip()
            if len(section) > 50:  # Skip tiny fragments
                queries.append({
                    'text': section,
                    'reply_emails': extract_emails(section)
                })
    
    return queries

def extract_emails(text):
    """Extract email addresses from text."""
    return re.findall(r'[\w.+-]+@[\w-]+\.[\w.-]+', text)

def is_relevant(query_text):
    """Match only the deployment's configured media expertise keywords."""
    text_lower = query_text.casefold()
    return [word for word in media_config()['keywords'] if word.casefold() in text_lower]

def generate_response(query_text, matches):
    """Render the user's approved template; never invent a founder biography."""
    config = media_config()
    store = _public_support.settings()
    fields = {key: store[key] for key in ('store_name', 'store_domain', 'signature_name')}
    fields['owner_bio'] = config.get('owner_bio', '')
    try:
        response = config['response_template'].format_map(fields)
    except (KeyError, ValueError, AttributeError, IndexError):
        raise RuntimeError('Media template must use only the documented identity placeholders') from None
    if not response.strip():
        raise RuntimeError('An approved media response template is required')
    return response

def archive_email(service, msg_id):
    """Archive an email (remove from inbox)."""
    service.users().messages().modify(
        userId='me', id=msg_id,
        body={'removeLabelIds': ['INBOX', 'UNREAD']}
    ).execute()

def create_reply_draft(service, to, subject, body, original_msg_id=None):
    """Create a draft reply."""
    msg = MIMEText(body, 'plain')
    msg['to'] = to
    msg['subject'] = f"Re: {subject}" if not subject.startswith('Re:') else subject
    msg['from'] = IMPERSONATE
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    
    draft_body = {'message': {'raw': raw}}
    if original_msg_id:
        draft_body['message']['threadId'] = original_msg_id
    
    draft = service.users().drafts().create(
        userId='me', body=draft_body
    ).execute()
    return draft

def send_email(service, to, subject, body):
    """Send only with this deployment's explicit email permission."""
    _public_support.require_email_send()
    msg = MIMEText(body, 'plain')
    msg['to'] = to
    msg['subject'] = subject
    msg['from'] = IMPERSONATE
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    
    result = service.users().messages().send(
        userId='me', body={'raw': raw}
    ).execute()
    return result

def main():
    config = media_config()  # Validate before opening any account.
    service = get_service()
    emails = get_sos_emails(service)
    
    if not emails:
        print("No new SOS emails to process.")
        return
    
    relevant_count = 0
    archived_count = 0
    responded_count = 0
    
    for email_meta in emails:
        email = get_email_content(service, email_meta['id'])
        queries = parse_queries(email['body'])
        
        has_relevant = False
        relevant_queries = []
        
        for query in queries:
            matches = is_relevant(query['text'])
            if matches:
                has_relevant = True
                relevant_queries.append({
                    'text': query['text'][:300],
                    'matches': matches,
                    'reply_emails': query['reply_emails']
                })
        
        if has_relevant:
            relevant_count += 1
            print(f"\n--- RELEVANT SOS EMAIL ---")
            print(f"Subject: {email['subject']}")
            print(f"Date: {email['date']}")
            
            for rq in relevant_queries:
                print(f"\nMatched keywords: {', '.join(rq['matches'])}")
                print(f"Query preview: {rq['text'][:200]}...")
                
                # Find reply email addresses
                reply_emails = rq['reply_emails']
                if not reply_emails:
                    reply_emails = extract_emails(email['body'])
                
                # Filter out SOS/system emails, keep journalist emails
                journalist_emails = [
                    e for e in reply_emails 
                    if not any(skip in e.lower() for skip in [
                        'sourceofsources', 'petershankman', 'unsubscribe',
                        'your-store', 'noreply', 'no-reply', 'mailer-daemon'
                    ])
                ]
                
                if journalist_emails:
                    response = generate_response(rq['text'], rq['matches'])
                    for je in journalist_emails[:1]:  # Reply to first journalist email only
                        try:
                            send_email(service, je, f"Re: {email['subject']}", response)
                            responded_count += 1
                            print(f"SENT response to: {je}")
                        except Exception as e:
                            print(f"Failed to send to {je}: {e}")
                            # Create draft as fallback
                            try:
                                create_reply_draft(service, je, email['subject'], response)
                                print(f"Created DRAFT for: {je}")
                            except Exception as e2:
                                print(f"Draft also failed: {e2}")
                else:
                    print(f"No journalist email found in query, skipping response")
            
            # Mark as read but keep in inbox
            service.users().messages().modify(
                userId='me', id=email['id'],
                body={'removeLabelIds': ['UNREAD']}
            ).execute()
        elif config.get('archive_irrelevant') is True:
            # Archiving requires an explicit local media rule.
            archive_email(service, email['id'])
            archived_count += 1
    
    print(f"\n=== SOS FILTER SUMMARY ===")
    print(f"Processed: {len(emails)} emails")
    print(f"Relevant: {relevant_count} (responded to {responded_count} queries)")
    print(f"Archived (irrelevant): {archived_count}")

if __name__ == '__main__':
    main()
