"""jex_submit must hand jex a real script file, whatever the jex version."""
import os
import subprocess

import pytest

import jex_tools


@pytest.fixture
def seen(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        paths = [a for a in cmd if os.path.isabs(a) and a != jex_tools.JEX_BIN]
        calls.append((cmd, {os.path.basename(p): (open(p).read(), os.access(p, os.X_OK)) for p in paths}))
        return subprocess.CompletedProcess(cmd, 0, '', '')

    monkeypatch.setattr(jex_tools.subprocess, 'run', fake_run)
    return calls


def test_script_is_an_executable_file(seen):
    result = jex_tools._jex_submit_sync('kelp', 'john', 'echo hi\n', None, False, None)
    cmd, files = seen[0]
    assert result['status'] == 'submitted' and '-' not in cmd
    assert files['stdin.sh'] == ('#!/bin/sh\necho hi\n', True)


def test_own_shebang_and_extra_entry_kept(seen):
    jex_tools._jex_submit_sync('kelp', None, '#!/usr/bin/perl\n', {'run.sh': 'x'}, False, 'run.sh')
    cmd, files = seen[0]
    assert files['stdin.sh'][0] == '#!/usr/bin/perl\n'
    assert cmd[cmd.index('--entry') + 1] == 'run.sh'
