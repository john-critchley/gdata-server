"""Runtime identity for Misc. Documentation: Notes misc-server/tools."""

import datetime
import hashlib
from importlib import metadata
import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import tokenize

logger = logging.getLogger(__name__)
MISC_VERSION = '2.3.3'
SOURCE_FILES = ('misc_mcp_server.py', 'misc_version.py', 'mcp_tool_plugins.py',
                'gdata_oauth.py', 'misc_webdav.py', 'imap_client.py',
                'outlook_mail_tools.py', 'outlook_imap.py', 'jex_tools.py')


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def process_started_at():
    try:
        boot = next(line.split()[1] for line in Path('/proc/stat').read_text().splitlines()
                    if line.startswith('btime '))
        ticks = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
        stamp = int(boot) + int(ticks) / os.sysconf('SC_CLK_TCK')
    except (OSError, ValueError, StopIteration):
        logger.warning('Cannot determine process start from /proc; reporting unknown', exc_info=True)
        return None
    return datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).isoformat()


def startup_info(root):
    """Capture identity once, before subsequent disk/Git/deployment changes."""
    root = Path(root).resolve()
    hashes = {name: file_hash(root/name) for name in SOURCE_FILES if (root/name).is_file()}
    manifest_path = root/'.misc-deployment.json'
    provenance = {'source': 'unavailable', 'git_commit': None, 'branch': None}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        expected = {name: item['sha256'] for name, item in manifest['files'].items()}
        matched = expected == hashes
        provenance = {'source': 'deployment_manifest', 'manifest_sha256': file_hash(manifest_path),
                      'declared_git_commit': manifest['git_commit'],
                      'git_commit': manifest['git_commit'] if matched else None,
                      'branch': manifest['branch'], 'source_matches_manifest': matched,
                      'deployed_utc': manifest.get('deployed_utc')}
    elif (root/'.git').exists():
        def git(*args):
            return subprocess.check_output(['git', '-C', str(root), *args], text=True, timeout=5).strip()
        provenance = {'source': 'git', 'git_commit': git('rev-parse', 'HEAD'),
                      'branch': git('rev-parse', '--abbrev-ref', 'HEAD'),
                      'dirty': bool(git('status', '--porcelain', '--untracked-files=all', '--', *SOURCE_FILES))}
    dependencies = {}
    for name in ('mcp', 'asyncpg', 'fastapi', 'uvicorn', 'starlette', 'httpx', 'webdav4'):
        try:
            dependencies[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            logger.warning('No installed version metadata for dependency %s', name, exc_info=True)
            dependencies[name] = None
    return {'server_version': MISC_VERSION, 'pid': os.getpid(), 'hostname': socket.gethostname(),
            'process_started_utc': process_started_at(),
            'identity_captured_utc': datetime.datetime.now(datetime.timezone.utc).isoformat(),
            'source_directory': str(root), 'source_sha256_at_start': hashes,
            'provenance': provenance, 'dependencies': dependencies}


def version_details(startup, tools, plugins):
    root = Path(startup['source_directory'])
    current = {name: file_hash(root/name) for name in startup['source_sha256_at_start']}
    plugin_details = []
    for plugin in plugins:
        path = Path(plugin.module_path)
        current_hash = None
        if path.is_file():
            with tokenize.open(path) as source:
                current_hash = hashlib.sha256(source.read().encode('utf-8')).hexdigest()
        loaded_hash = plugin.source_sha256
        plugin_details.append({'name': plugin.name, 'module_path': str(path),
                               'loaded_source_sha256': loaded_hash, 'current_source_sha256': current_hash,
                               'source_matches_loaded': current_hash == loaded_hash if loaded_hash else None})
    catalogue_hash = hashlib.sha256(json.dumps(tools, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return {**startup, 'source_sha256_now': current,
            'source_changed_since_start': current != startup['source_sha256_at_start'],
            'tools': tools, 'tool_catalogue_sha256': catalogue_hash, 'plugins': plugin_details}
