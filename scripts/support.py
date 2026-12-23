#!/usr/bin/env python3
"""Public setup CLI. No email sends, refunds, order edits or scheduler writes."""
from pathlib import Path
import argparse
import json
import os
import shlex
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from public_support import REPO, config_path, secret_path, settings
from support_public import gmail, scan, shopify
from support_public.state import atomic_json


def init(args):
    path = config_path()
    if path.exists():
        raise RuntimeError('Config already exists; edit it instead of overwriting it')
    config = json.loads((REPO / 'config/support.example.json').read_text())
    if args.support_email:
        config['support_email'] = args.support_email
        config['gmail']['expected_account'] = args.support_email
    if args.timezone:
        from zoneinfo import ZoneInfo
        ZoneInfo(args.timezone)
        config['timezone'] = args.timezone
    atomic_json(path, config)
    policy = REPO / 'config/policy.local.md'
    if not policy.exists():
        policy.write_text((REPO / 'config/policy.example.md').read_text())
        policy.chmod(0o600)
    print('Created private config and policy. Tailor both before connecting accounts. Schedules and writes remain disabled.')


def gmail_auth(args):
    config = settings(required=True)
    if config['gmail'].get('auth') != 'oauth':
        raise RuntimeError('This command is for Gmail user OAuth; see references/gmail.md for Workspace delegation')
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_secrets_file(secret_path('gmail-client.json'), config['gmail']['scopes'])
    credentials = flow.run_local_server(host='localhost', port=0, open_browser=not args.no_browser,
        authorization_prompt_message='Authorize in the browser on this computer. Do not share the sign-in URL.',
        success_message='Authorization received. You can close this tab.')
    atomic_json(secret_path('gmail-token.json'), json.loads(credentials.to_json()))
    gmail.service()  # Verify authenticated primary mailbox, never print the token.
    print('Gmail account verified. Token stored privately in the secrets directory.')


def doctor(args):
    config = settings(required=True)
    scan.validate_scan_scope(config)
    policy = Path(config['policy_file'])
    if not policy.is_absolute(): policy = REPO / policy
    if not policy.is_file():
        raise RuntimeError('Configure a private store support policy first')
    gmail.service()
    result = {'gmail': 'verified', 'policy_file': 'present', 'scope': 'full_inbox_and_spam'}
    if config['shopify']['mode'] == 'api':
        result.update(shopify.doctor())
    elif config['shopify']['mode'] == 'claude_connector':
        result['shopify'] = 'requires_verification_inside_claude; Python cannot access connector credentials'
    else:
        raise ValueError('shopify.mode must be api or claude_connector')
    print(json.dumps(result, indent=2))


def run_scan(args):
    config = settings(required=True)
    def preflight():
        if config['shopify']['mode'] == 'api':
            shopify.doctor()
        elif config['shopify']['mode'] != 'claude_connector':
            raise ValueError('Configure Shopify API or claude_connector mode')
    result = scan.acquire(None, config, REPO / '.local', preflight=preflight)
    if config['shopify']['mode'] == 'claude_connector':
        result['shopify_review'] = 'use authenticated Claude tools before reviewing order cases'
    print(json.dumps(result, indent=2))


def schedule(args):
    config = settings(required=True)
    scan.validate_scan_scope(config)
    if args.format == 'agent':
        print(json.dumps({'enabled': False, 'schedule': {'kind': 'cron', 'expr': scan.CRON, 'tz': config['timezone']},
            'prompt': (REPO / 'config/scheduled-scan.md').read_text()}, indent=2))
    else:
        # Outputs only. Do not modify an existing crontab from setup.
        command = [str(REPO / '.venv/bin/python'), str(REPO / 'scripts/support.py'), 'scan']
        print('# Acquisition only. Use an agent scheduler for full review and authorised actions.')
        print('# Verify CRON_TZ support in your cron implementation, or use the agent JSON schedule.')
        print('CRON_TZ=' + config['timezone'])
        print(scan.CRON + ' ' + shlex.join(command))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    command = sub.add_parser('init', help='Create private config; no overwrites')
    command.add_argument('--support-email')
    command.add_argument('--timezone')
    command.set_defaults(run=init)
    command = sub.add_parser('gmail-auth', help='Authorize your own Gmail account locally')
    command.add_argument('--no-browser', action='store_true', help='Use with a local SSH tunnel; see Gmail setup')
    command.set_defaults(run=gmail_auth)
    command = sub.add_parser('doctor', help='Read-only connection and scope checks')
    command.set_defaults(run=doctor)
    command = sub.add_parser('scan', help='Acquire ALL Inbox and Spam pages/threads, without sending')
    command.set_defaults(run=run_scan)
    command = sub.add_parser('schedule', help='Print schedule, never installs or enables it')
    command.add_argument('--format', choices=['cron', 'agent'], default='agent')
    command.set_defaults(run=schedule)
    command = sub.add_parser('finalize', help='Check an exact, complete candidate review')
    command.add_argument('--decisions', type=Path, required=True)
    command.set_defaults(run=lambda args: print(json.dumps(scan.finalize(REPO / '.local', json.loads(args.decisions.read_text())), indent=2)))
    args = parser.parse_args()
    try:
        args.run(args)
    except Exception as exc:
        # Setup helpers raise secret-free errors; API libraries may not. Keep
        # exception bodies out of public logs and chats.
        safe = isinstance(exc, (RuntimeError, ValueError)) and type(exc).__module__ == 'builtins'
        print('FAILED: ' + (str(exc) if safe else type(exc).__name__ + '; check setup privately'), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
