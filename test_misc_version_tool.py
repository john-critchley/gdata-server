"""Offline runtime identity regressions. Run: python3 -m pytest test_misc_version_tool.py."""
import hashlib
import json
from pathlib import Path
import subprocess

import pytest
import mcp_tool_plugins
import misc_version


@pytest.fixture
def source(tmp_path, monkeypatch):
    (tmp_path/'misc_mcp_server.py').write_text('original source\n')
    monkeypatch.setattr(misc_version.metadata, 'version', lambda name: 'fixture-'+name)
    return tmp_path


def manifest(root):
    value = {'git_commit': 'a'*40, 'branch': 'origin/m', 'deployed_utc': '2026-12-16T00:00:00Z',
             'files': {'misc_mcp_server.py': {'sha256': misc_version.file_hash(root/'misc_mcp_server.py')}}}
    (root/'.misc-deployment.json').write_text(json.dumps(value))
    return value


def test_startup_provenance_survives_later_file_and_manifest_replacement(source):
    expected = manifest(source)
    startup = misc_version.startup_info(source)
    assert startup['provenance']['git_commit'] == expected['git_commit']
    assert startup['provenance']['source_matches_manifest'] is True
    before = misc_version.version_details(startup, [], [])
    assert before['source_changed_since_start'] is False
    (source/'misc_mcp_server.py').write_text('replacement without restart\n')
    newer = manifest(source)
    newer['git_commit'] = 'b'*40
    (source/'.misc-deployment.json').write_text(json.dumps(newer))
    after = misc_version.version_details(startup, [], [])
    assert after['source_changed_since_start'] is True
    assert after['provenance']['git_commit'] == expected['git_commit']
    assert after['source_sha256_at_start'] == startup['source_sha256_at_start']
    assert after['source_sha256_now'] != after['source_sha256_at_start']


def test_unmatched_manifest_does_not_claim_a_running_commit(source):
    declared = manifest(source)
    (source/'misc_mcp_server.py').write_text('unexpected source\n')
    provenance = misc_version.startup_info(source)['provenance']
    assert provenance['source_matches_manifest'] is False
    assert provenance['git_commit'] is None
    assert provenance['declared_git_commit'] == declared['git_commit']


def test_absent_identity_and_deleted_source_are_explicit(source):
    startup = misc_version.startup_info(source)
    assert startup['provenance']['source'] == 'unavailable'
    assert startup['provenance']['git_commit'] is None
    (source/'misc_mcp_server.py').unlink()
    result = misc_version.version_details(startup, [], [])
    assert result['source_sha256_now']['misc_mcp_server.py'] is None
    assert result['source_changed_since_start'] is True


def test_git_identity_reports_uncommitted_runtime_source(source):
    def git(*args):
        return subprocess.check_output(['git','-C',str(source),*args],text=True).strip()
    git('init','-q')
    git('add','misc_mcp_server.py')
    git('-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','Fixture')
    clean = misc_version.startup_info(source)['provenance']
    assert clean['source'] == 'git'
    assert clean['git_commit'] == git('rev-parse','HEAD')
    assert clean['dirty'] is False
    (source/'misc_mcp_server.py').write_text('dirty\n')
    assert misc_version.startup_info(source)['provenance']['dirty'] is True


def test_failed_plugin_reload_reports_the_actual_retained_source(source):
    path = source/'fixture_tools.py'
    good = "from mcp_tool_plugins import mcp_tool\n@mcp_tool('fixture','Fixture',{'type':'object'})\ndef fixture():\n    return 'good'\n"
    path.write_text(good)
    startup = misc_version.startup_info(source)
    plugins = mcp_tool_plugins.discover_tools([str(source)])
    old_hash = hashlib.sha256(good.encode()).hexdigest()
    assert plugins[0].source_sha256 == old_hash
    path.write_text('raise RuntimeError("broken plugin update")\n')
    retained = mcp_tool_plugins.discover_tools([str(source)])
    tools = [{'name':'version','inputSchema':{'type':'object'}}]
    result = misc_version.version_details(startup, tools, retained)
    assert result['plugins'][0]['loaded_source_sha256'] == old_hash
    assert result['plugins'][0]['source_matches_loaded'] is False
    assert result['tools'] == tools
    assert result['tool_catalogue_sha256'] == hashlib.sha256(json.dumps(tools,sort_keys=True,separators=(',',':')).encode()).hexdigest()
