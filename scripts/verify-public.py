#!/usr/bin/env python3
"""Static package checks. No workflow imports, live credentials or network."""
import ast
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
TOKEN = re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{30,}|shp(?:at|ss|ca|pa)_[A-Za-z0-9_-]{20,}|AIza[A-Za-z0-9_-]{30,}|sk-(?:proj-)?[A-Za-z0-9_-]{24,}|AKIA[A-Z0-9]{16})\b')
KEY = re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----')
FORBIDDEN = {'.secrets', '.local', 'node_modules', '__pycache__', '.venv', 'logs', 'state', 'exports', 'attachments'}
PRIVATE_FILES = {'.shopify-credentials', '.ga-service-account.json', 'support-send-ledger.json',
                 'support-case-state.json', 'support-refund-actions.json', 'warehouse-composer-draft.json'}


def check(files):
    errors, syntax = [], 0
    for rel, raw in files.items():
        path = Path(rel)
        if FORBIDDEN.intersection(path.parts) or path.name in PRIVATE_FILES or '.local.' in path.name:
            errors.append((rel, 'private_runtime_file'))
        try:
            text = raw.decode()
        except UnicodeError:
            errors.append((rel, 'unexpected_binary_file'))
            continue
        if TOKEN.search(text) or KEY.search(text):
            errors.append((rel, 'possible_credential; value_redacted'))
        try:
            if path.suffix == '.py':
                ast.parse(text, filename=rel)
                syntax += 1
            elif path.suffix in {'.js', '.mjs'}:
                # node --check parses only, never executes the script.
                result = subprocess.run(['node', '--check', str(ROOT / path)], capture_output=True)
                syntax += 1
                if result.returncode: errors.append((rel, 'javascript_syntax'))
            elif path.suffix == '.json':
                json.loads(text)
        except (SyntaxError, json.JSONDecodeError):
            errors.append((rel, 'syntax'))
        if path.suffix == '.md':
            for link in re.findall(r'\]\(([^)]+)\)', text):
                if re.match(r'^(?:https?://|mailto:|#)', link): continue
                target = link.split('#', 1)[0]
                if target and not (ROOT / path.parent / target).exists():
                    errors.append((rel, 'broken_relative_link:' + target))
    return errors, syntax


def main():
    # Once Git exists, verify the index so ignored private runtime data is not
    # accidentally inspected or included. Before init, inspect source files only.
    git = (ROOT / '.git').exists()
    if git:
        names = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode().split('\0')
        files = {n: (ROOT / n).read_bytes() for n in filter(None, names)}
    else:
        files = {str(p.relative_to(ROOT)): p.read_bytes() for p in ROOT.rglob('*')
                 if p.is_file() and not FORBIDDEN.intersection(p.relative_to(ROOT).parts)}
    errors, syntax = check(files)
    config = json.loads((ROOT / 'config/support.example.json').read_text())
    if config['schedule'] != {'enabled': False, 'cron': '0 0,3,6,9,12,15,18,21 * * *', 'full_scan_required': True}:
        errors.append(('config/support.example.json', 'unsafe_schedule_defaults'))
    if any(config['legacy'].get(k) for k in ['enabled', 'policy_reviewed', 'allow_email_sends', 'allow_shopify_writes']):
        errors.append(('config/support.example.json', 'unsafe_action_defaults'))
    for rel in json.loads((ROOT / 'scripts/source-inventory.json').read_text())['scripts']:
        if rel not in files: errors.append((rel, 'retained_source_missing'))
    print(json.dumps({'files_checked': len(files), 'syntax_files_checked': syntax,
                      'problems': [{'path': p, 'reason': r} for p, r in errors],
                      'network_or_workflow_execution': False}, indent=2))
    return bool(errors)


if __name__ == '__main__': sys.exit(main())
