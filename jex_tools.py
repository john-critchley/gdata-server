"""jex job submission and reply-mail tools for the misc MCP server.

jex submits signed shell scripts to remote hosts over UUCP (see Notes key
jex). Replies land as local mbox mail for the submitter, not in the
IMAP mailbox the email_* tools read -- hence the separate jex_mail_*
tools here. See Notes key: misc-server/jex-tools.
"""

import asyncio
import json
import os
import re
import subprocess
import tempfile
from email import policy
from email.parser import BytesParser

from mcp_tool_plugins import mcp_tool

JEX_BIN = os.getenv('JEX_BIN', '/usr/local/bin/jex')
JEX_MAILBOX = os.getenv('JEX_MAILBOX', '/var/mail/john')
_SUBMIT_TIMEOUT = 30


def _jex_submit_sync(host, user, script, files, dry_run, entry):
    with tempfile.TemporaryDirectory() as tmpdir:
        extra_paths = []
        for name, content in (files or {}).items():
            if not re.match(r'\A[A-Za-z0-9_][A-Za-z0-9_.-]*\Z', name):
                return {'status': 'error', 'error': f'invalid file name: {name}'}
            path = os.path.join(tmpdir, name)
            with open(path, 'w') as fh:
                fh.write(content)
            extra_paths.append(path)

        cmd = [JEX_BIN, 'submit', host]
        if user:
            cmd += ['--user', user]
        if entry and entry in (files or {}):
            cmd += ['--entry', entry]
        if dry_run:
            cmd += ['--dry-run']
        # The script goes to jex as a real file: older jex (kelp) does not read
        # '-' as stdin and would submit whatever file of that name is in cwd.
        name = entry if entry and entry not in (files or {}) else 'stdin.sh'
        if not re.match(r'\A[A-Za-z0-9_][A-Za-z0-9_.-]*\Z', name) or name in (files or {}):
            return {'status': 'error', 'error': f'invalid entry name: {name}'}
        script_path = os.path.join(tmpdir, name)
        with open(script_path, 'w') as fh:
            fh.write(script if script.startswith('#!') else '#!/bin/sh\n' + script)
        os.chmod(script_path, 0o755)
        cmd += [script_path] + extra_paths

        try:
            proc = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=_SUBMIT_TIMEOUT,
            )
        except subprocess.TimeoutExpired as exc:
            return {'status': 'error', 'error': f'jex submit timed out: {exc}'}
        except FileNotFoundError as exc:
            return {'status': 'error', 'error': f'jex binary not found: {exc}'}

        return {
            'status': 'submitted' if proc.returncode == 0 else 'error',
            'returncode': proc.returncode,
            'host': host,
            'user': user,
            'dry_run': dry_run,
            'stdout': proc.stdout,
            'stderr': proc.stderr,
        }


def _split_mbox(path):
    with open(path, 'rb') as fh:
        data = fh.read()
    parts = re.split(rb'(?m)^From .*\n', data)
    return [p for p in parts if p.strip()]


def _parse_mbox_message(raw):
    return BytesParser(policy=policy.default).parsebytes(raw)


def _jex_mail_list_sync(limit, subject_contains):
    if not os.path.exists(JEX_MAILBOX):
        return {'status': 'error', 'error': f'mailbox not found: {JEX_MAILBOX}'}
    raw_messages = _split_mbox(JEX_MAILBOX)
    entries = []
    for index, raw in enumerate(raw_messages, start=1):
        msg = _parse_mbox_message(raw)
        subject = msg.get('Subject', '')
        if subject_contains and subject_contains.lower() not in subject.lower():
            continue
        entries.append({
            'index': index,
            'from': msg.get('From', ''),
            'subject': subject,
            'date': msg.get('Date', ''),
        })
    entries = entries[-limit:]
    return {'status': 'ok', 'mailbox': JEX_MAILBOX, 'count': len(entries), 'messages': entries}


def _jex_mail_read_sync(index):
    if not os.path.exists(JEX_MAILBOX):
        return {'status': 'error', 'error': f'mailbox not found: {JEX_MAILBOX}'}
    raw_messages = _split_mbox(JEX_MAILBOX)
    if index < 1 or index > len(raw_messages):
        return {'status': 'error', 'error': f'no message at index {index} (mailbox has {len(raw_messages)})'}
    msg = _parse_mbox_message(raw_messages[index - 1])
    headers = {key: msg[key] for key in msg.keys()}
    body = ''
    for part in msg.walk():
        if part.get_content_type() == 'text/plain' and part.get_content_disposition() != 'attachment':
            body = part.get_content()
            break
    if not body and not msg.is_multipart():
        body = msg.get_content()
    return {'status': 'ok', 'mailbox': JEX_MAILBOX, 'index': index, 'headers': headers, 'body': body}


@mcp_tool(
    name='jex_submit',
    description=(
        'Submit a signed shell script as a jex job to a remote host over UUCP. '
        'Results arrive asynchronously as mail -- read them with jex_mail_list/'
        'jex_mail_read, not email_list/email_read. See notes key: misc-server/jex-tools'
    ),
    input_schema={
        'type': 'object',
        'properties': {
            'host': {'type': 'string', 'description': 'Target jex node, e.g. kelp, bacon, pomelo, radagast, macmini'},
            'script': {'type': 'string', 'description': '/bin/sh script body to run on the target host'},
            'user': {'type': 'string', 'description': 'Target user on the remote host (default: local submitting user)'},
            'files': {
                'type': 'object',
                'description': 'Optional extra files to bundle alongside the script: {filename: content}',
            },
            'entry': {'type': 'string', 'description': 'Entry-point filename override (default: the script itself)'},
            'dry_run': {'type': 'boolean', 'default': False, 'description': 'Build and report the bundle without submitting it'},
        },
        'required': ['host', 'script'],
    },
)
async def jex_submit(host, script, user=None, files=None, entry=None, dry_run=False):
    host = (host or '').strip()
    script = script or ''
    if not host:
        return {'status': 'error', 'error': 'host is required'}
    if not script.strip():
        return {'status': 'error', 'error': 'script is required'}
    return await asyncio.to_thread(_jex_submit_sync, host, user, script, files, bool(dry_run), entry)


@mcp_tool(
    name='jex_mail_list',
    description=(
        'List jex job-result mail from the local reply mailbox (not the IMAP '
        'mailbox used by email_list). See notes key: misc-server/jex-tools'
    ),
    input_schema={
        'type': 'object',
        'properties': {
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200, 'default': 20},
            'subject_contains': {'type': 'string', 'default': 'jex:', 'description': 'Case-insensitive subject filter; empty string disables filtering'},
        },
        'required': [],
    },
)
async def jex_mail_list(limit=20, subject_contains='jex:'):
    return await asyncio.to_thread(_jex_mail_list_sync, int(limit), subject_contains)


@mcp_tool(
    name='jex_mail_read',
    description=(
        'Read a full jex job-result message by index (from jex_mail_list) from '
        'the local reply mailbox. See notes key: misc-server/jex-tools'
    ),
    input_schema={
        'type': 'object',
        'properties': {
            'index': {'type': 'integer', 'minimum': 1, 'description': 'Message index as returned by jex_mail_list'},
        },
        'required': ['index'],
    },
)
async def jex_mail_read(index):
    return await asyncio.to_thread(_jex_mail_read_sync, int(index))
