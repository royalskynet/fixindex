#!/usr/bin/env python3
"""shrimp-memory 借鑑：機器可讀驗證狀態、環境邊界、證據指標。

三個 frontmatter 欄位全部選填；舊條目沒有也必須照常解析與命中。
"""
import json, os, re, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
import fxauto
import fxmeta


def test_build_entry_metadata():
    entry = fxauto.build_entry(
        '0001', 'zsh glob crash', ['zsh glob crash'], 'root', 'fix',
        'pytest test_x.py -q -> 3 passed', 'slug', evidence='pytest output 3 passed',
        environment=['darwin', 'zsh'])
    fm, _ = fxmeta.parse_frontmatter_full(entry)
    assert fm.get('verification_status') == 'verified_local', fm
    assert fm.get('environment') == ['darwin', 'zsh'], fm
    assert fm.get('evidence') == ['pytest output 3 passed'], fm

    unverified = fxauto.build_entry('0002', 't', ['s'], 'root', 'fix', '', 'slug')
    fm2, _ = fxmeta.parse_frontmatter_full(unverified)
    assert fm2.get('verification_status') == 'unknown', fm2

    legacy = fxauto.build_entry('0003', 't', ['s'], 'root', 'fix', 'verified', 'slug')
    fm3, _ = fxmeta.parse_frontmatter_full(legacy)
    assert fm3.get('verification_status') == 'unknown', fm3  # 占位文字不算證據


def test_legacy_unknown_keys_survive_normalize():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, '0001-legacy.md')
        original = '''---
id: "0001"
slug: legacy
title: legacy
symptoms:
  - legacy symptom
status: active
supersedes: []
related: []
custom_future_key: keep me
---

# 0001 legacy

## §1 Symptom

legacy symptom
'''
        open(path, 'w').write(original)
        assert fxmeta.normalize_file(path, dry=False)['changed'] in (True, False)
        fm, _ = fxmeta.parse_frontmatter_full(open(path).read())
        assert fm['custom_future_key'] == 'keep me', fm
        assert 'verification_status' not in fm, fm  # 不批次回填、normalize 也不造假


FM = '''---
id: "{id}"
slug: t
title: shell temp cwd probe
verification_status: {vs}
environment: {env}
evidence: {evidence}
symptoms:
  - shell temp cwd probe
status: active
supersedes: []
related: []
---

# {id} x

## §1 Symptom

shell temp cwd probe fails in write-deny cwd
'''


def run_search(fixdir, *extra):
    env = dict(os.environ, FIXINDEX_DIR=fixdir, FIXINDEX_SEMANTIC='0')
    return subprocess.run([sys.executable, os.path.join(HERE, 'fxsearch.py'),
                           'shell temp cwd probe', '--json', *extra],
                          capture_output=True, text=True, env=env)


def test_search_ranking_and_evidence():
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, '0001-failed.md'), 'w').write(
            FM.format(id='0001', vs='failed', env='[linux]', evidence='[]'))
        open(os.path.join(d, '0002-verified.md'), 'w').write(
            FM.format(id='0002', vs='verified_local', env='[linux]', evidence='[pytest: 3 passed]'))
        hits = json.loads(run_search(d).stdout)['hits']
        assert [h['key'][:4] for h in hits] == ['0002', '0001'], hits
        assert hits[0]['verification_status'] == 'verified_local', hits[0]
        assert hits[0]['evidence'] == ['pytest: 3 passed'], hits[0]

        open(os.path.join(d, '0003-darwin.md'), 'w').write(
            FM.format(id='0003', vs='verified_local', env='[darwin, zsh]', evidence='[]'))
        hits = json.loads(run_search(d, '--env', 'darwin').stdout)['hits']
        assert hits[0]['key'].startswith('0003'), hits


def test_fxauto_end_to_end_verification_and_env():
    with tempfile.TemporaryDirectory() as d:
        fixdir = os.path.join(d, 'fixes')
        os.makedirs(fixdir)
        subprocess.run(['git', 'init', '-q', d], check=True)
        env = dict(os.environ, FIXINDEX_DIR=fixdir, FIXINDEX_INDEX=os.path.join(d, 'FIX-INDEX.md'))
        pipe = ('SYMPTOM: unique temporal metadata symptom\n'
                'ROOT: missing machine-readable verification metadata\n'
                'FIX: write verification status and environment boundary\n'
                'VERIFY: python3 test_memory_metadata.py -> PASS\n'
                'ENV: darwin,zsh\n'
                'EVIDENCE: local pytest output PASS\n'
                'RULE: evidence beats memory\n')
        r = subprocess.run([sys.executable, os.path.join(HERE, 'fxauto.py'), '--commit'],
                           input=pipe, capture_output=True, text=True, env=env)
        assert r.returncode == 0, (r.stdout, r.stderr)
        files = [f for f in os.listdir(fixdir) if f.endswith('.md')]
        assert len(files) == 1, files
        fm, _ = fxmeta.parse_frontmatter_full(open(os.path.join(fixdir, files[0])).read())
        assert fm.get('verification_status') == 'verified_local', fm
        assert fm.get('environment') == ['darwin', 'zsh'], fm
        assert fm.get('evidence') == ['local pytest output PASS'], fm


if __name__ == '__main__':
    test_build_entry_metadata()
    test_legacy_unknown_keys_survive_normalize()
    test_search_ranking_and_evidence()
    test_fxauto_end_to_end_verification_and_env()
    print('PASS memory metadata')
