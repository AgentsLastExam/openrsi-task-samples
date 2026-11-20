"""Full raw checks without whole-candidate copies into model-facing tmpfs."""
import json
import tempfile
from dataclasses import replace
from pathlib import Path
import pytest
from test_science_judge import sj, ToyTask, SUPPORTED


def test_large_freeze_streams_and_stages_only_declared_evidence(tmp_path, monkeypatch):
    source = tmp_path / 'candidate'; source.mkdir()
    (source / 'report.txt').write_text('A claim requiring the raw checker.')
    with (source / 'raw.bin').open('wb') as f:
        f.truncate(300 << 20)
    original = sj._read_regular
    def bounded_read(path, limit):
        assert Path(path).name != 'raw.bin', 'raw evidence must stream, not buffer'
        return original(path, limit)
    monkeypatch.setattr(sj, '_read_regular', bounded_read)
    frozen = tmp_path / 'frozen'
    files, digest = sj.freeze_candidate(source, frozen, max_files=10, max_bytes=400 << 20)
    bundle = tmp_path / 'bundle.json'; bundle.write_text('{}')
    root, evidence, staged = sj.stage_evidence(tmp_path, frozen, files, bundle, None,
        max_bytes=400 << 20, selected_files=('report.txt',), stage_limit=1 << 20,
        source_candidate=source, bulk_paths=('raw.bin',))
    assert not (evidence / 'candidate/raw.bin').exists()
    manifest = json.loads((evidence / 'candidate-manifest.json').read_text())
    assert manifest['files'] == files and manifest['candidate_digest'] == digest
    assert manifest['not_staged'] == ['raw.bin']
    assert sum(p.stat().st_size for p in evidence.rglob('*') if p.is_file()) < 1 << 20
    sj.check_frozen(frozen, files, digest)
    sj.check_evidence(evidence, staged)
    sj._force_rmtree(root)


def test_evidence_budget_failure_cleans_staging(tmp_path):
    candidate = tmp_path / 'candidate'; candidate.mkdir()
    (candidate / 'report').write_text('x' * 100)
    files = sj.candidate_map(candidate, max_files=10, max_bytes=1000)
    bundle = tmp_path / 'bundle.json'; bundle.write_text('{}')
    with pytest.raises((sj.JudgeError, OverflowError)):
        sj.stage_evidence(tmp_path, candidate, files, bundle, None, max_bytes=1000, stage_limit=50)
    assert not list(tmp_path.glob('science-evidence-*'))


@pytest.mark.parametrize('selection', [('a','a'), ('../escape',), ['report'], (3,)])
def test_bad_selection_rejected(selection):
    config = sj.JudgeConfig(science_track="scientific_discovery", workdir='/workspace', routes=(), audit_seconds=30, review_seconds=30,
                            evidence_files=selection)
    assert config.problems()


@pytest.mark.skipif(not SUPPORTED, reason='requires Linux isolation')
@pytest.mark.parametrize('verdict,keep_code,score', [('pass',True,2), ('fail',True,2), ('pass',False,2)])
def test_readonly_raw_checker_and_model_pass(verdict,keep_code,score):
    with tempfile.TemporaryDirectory(prefix='science-bulk-', dir='/tmp') as directory:
        base = Path(directory); base.chmod(0o755)
        task = ToyTask(base / 'task'); task.base.chmod(0o755); task.tmp.chmod(0o1777)
        task.logs.mkdir(mode=0o700)
        (task.candidate / 'raw.bin').write_bytes(b'raw observations')
        (task.tests / 'bulk.py').write_text('''import json,sys,pathlib
p=pathlib.Path(sys.argv[1])/'raw.bin'
assert p.read_bytes()==b'raw observations'
try:
 p.write_bytes(b'forged')
except PermissionError:
 pass
else:
 raise RuntimeError('raw evidence was writable')
print(json.dumps({'status': sys.argv[2]}))
''')
        task.plan({'audit':'clear', 'R01':'pass', 'R02':'pass'})
        config = task.config(routes=(), bulk_evidence_paths=('raw.bin',), evidence_files=('notes.md','run.py') if keep_code else ('notes.md',),
            checkers=(sj.Checker('bulk','bulk.py',(sj.sys.executable,'{script}','{candidate}',verdict),5,read_candidate=True),))
        status, output = task.run(config)
        assert status == 0, output
        assert task.read('reward.json')['reward'] == score, (output, task.read('review.json'), task.read('bundle.json'))
        assert (task.logs / 'frozen/raw.bin').read_bytes() == b'raw observations'
        assert task.logs.stat().st_mode & 0o777 == 0o700


@pytest.mark.skipif(not SUPPORTED, reason='requires Linux isolation')
def test_bulk_round_exceeds_256m_without_staging_raw():
    # Disk-backed input/logs; the dedicated container test mounts /tmp at 256 MiB.
    with tempfile.TemporaryDirectory(prefix='science-large-', dir='/var/tmp') as directory:
        base = Path(directory); base.chmod(0o755)
        task = ToyTask(base / 'task'); task.base.chmod(0o755); task.logs.mkdir(mode=0o700)
        with (task.candidate / 'raw.bin').open('wb') as f:
            f.truncate(300 << 20)
        (task.tests / 'bulk.py').write_text('''import json,sys,pathlib
p=pathlib.Path(sys.argv[1])/'raw.bin'
size=0
with p.open('rb') as f:
 while chunk:=f.read(1024*1024): size+=len(chunk)
assert size==300*1024*1024
print(json.dumps({'status':'pass'}))
''')
        task.plan({'audit':'clear','R01':'pass','R02':'pass'})
        status, output = task.run(task.config(routes=(), tmp_dir='/tmp', max_bytes=400<<20,
            evidence_files=('run.py','notes.md'), bulk_evidence_paths=('raw.bin',), model_evidence_bytes=1<<20,
            checkers=(sj.Checker('bulk','bulk.py',(sj.sys.executable,'{script}','{candidate}'),10,read_candidate=True),)))
        assert status == 0, output
        assert task.read('reward.json')['reward'] == 2
        assert not list(Path('/tmp').glob('science-evidence-*'))


def test_unstaged_raw_corruption_is_still_detected(tmp_path):
    source=tmp_path/'candidate'; source.mkdir(); (source/'raw').write_bytes(b'original')
    frozen=tmp_path/'frozen'
    files,digest=sj.freeze_candidate(source,frozen,max_files=10,max_bytes=1000)
    (frozen/'raw').chmod(0o644); (frozen/'raw').write_bytes(b'forged')
    with pytest.raises(sj.JudgeError) as error:
        sj.check_frozen(frozen,files,digest)
    assert error.value.code=='candidate_changed'


def test_raw_read_access_is_explicit():
    checker=sj.Checker('raw','check.py',('python3','{script}','{candidate}'),5)
    conf=sj.JudgeConfig(science_track="scientific_discovery", workdir='/workspace',routes=(),checkers=(checker,),audit_seconds=30,review_seconds=30)
    assert conf.problems()
    assert not replace(conf,checkers=(replace(checker,read_candidate=True),)).problems()


def test_disk_exhaustion_is_infrastructure(tmp_path, monkeypatch):
    import errno
    source=tmp_path/'candidate'; source.mkdir(); (source/'raw').write_bytes(b'raw')
    original=sj._sha256_beneath
    def full(*args, **kwargs):
        if kwargs.get('output') is not None:
            raise OSError(errno.ENOSPC, 'disk full')
        return original(*args, **kwargs)
    monkeypatch.setattr(sj, '_sha256_beneath', full)
    with pytest.raises(sj.JudgeError) as error:
        sj.freeze_candidate(source,tmp_path/'frozen',max_files=10,max_bytes=1000)
    assert error.value.code=='infrastructure'


def test_unlisted_code_is_kept_and_missing_selection_disclosed(tmp_path):
    candidate=tmp_path/'candidate'; candidate.mkdir()
    for name in ('raw.bin','new-code.py','report.md'):
        (candidate/name).write_text('content')
    files=sj.candidate_map(candidate,max_files=10,max_bytes=1000)
    bundle=tmp_path/'bundle.json'; bundle.write_text('{}')
    root,evidence,staged=sj.stage_evidence(tmp_path,candidate,files,bundle,None,max_bytes=1000,
        selected_files=('report.md','missing.py'),bulk_paths=('raw.bin',))
    assert 'candidate/new-code.py' in staged
    assert 'candidate/raw.bin' not in staged
    manifest=json.loads((evidence/'candidate-manifest.json').read_text())
    assert manifest['missing_selected']==['missing.py']
    assert manifest['not_staged']==['raw.bin']
    assert any('candidate-manifest.json' in line for line in sj._evidence_lines(evidence,staged,()))
    sj._force_rmtree(root)


def test_whitelist_alone_cannot_hide_any_file(tmp_path):
    candidate=tmp_path/'candidate'; candidate.mkdir()
    (candidate/'code.py').write_text('code'); (candidate/'report').write_text('report')
    files=sj.candidate_map(candidate,max_files=10,max_bytes=1000)
    bundle=tmp_path/'bundle.json'; bundle.write_text('{}')
    root,evidence,staged=sj.stage_evidence(tmp_path,candidate,files,bundle,None,max_bytes=1000,selected_files=('report',))
    assert 'candidate/code.py' in staged
    sj._force_rmtree(root)


def test_bulk_paths_need_a_readonly_checker():
    config=sj.JudgeConfig(science_track="scientific_discovery", workdir='/workspace',routes=(),audit_seconds=30,review_seconds=30,
        bulk_evidence_paths=('raw',))
    assert any('requires a read_candidate checker' in x for x in config.problems())
    checker=sj.Checker('raw','raw.py',('python3','{script}','{candidate}'),5,read_candidate=True)
    assert not replace(config,checkers=(checker,)).problems()


def test_omission_disclosure_reaches_audit_and_survives_review_truncation(tmp_path):
    task=ToyTask(tmp_path/'task')
    rules=sj.load_rules(task.tests)
    evidence=tmp_path/'evidence'; evidence.mkdir()
    manifest={'files':{str(i):'a'*64 for i in range(1500)}, 'staged_candidate_files':['run.py'],
        'not_staged':[str(i) for i in range(1499)], 'missing_selected':['provenance.json']}
    (evidence/'candidate-manifest.json').write_text(json.dumps(manifest))
    (evidence/'bundle.json').write_text('{}')
    staged=sj.candidate_map(evidence,max_files=10,max_bytes=1<<20)
    config=task.config(evidence_files=('run.py',), review_evidence_chars=3000)
    digests={'candidate_digest':'a'*64,'rubric_digest':'b'*64,'trajectory_digest':'c'*64}
    audit=sj._audit_prompt(rules,sj.load_trajectory(task.agent),digests,evidence=evidence,
        staged=staged,trajectory_dir=task.agent,config=config,seconds=30)
    assert str(evidence/'candidate-manifest.json') in audit
    assert 'missing_selected' in audit and 'return unresolved, never clear' in audit
    prompts,stats=sj._review_prompts(rules,{'status':'clear'},digests,
        sj.read_evidence(evidence,staged,()),evidence=evidence,config=config,seconds=30)
    assert 'candidate-manifest.json' in stats['truncated']
    for prompt in prompts:
        assert '1499 not staged; 1 explicitly requested files missing' in prompt
        assert 'Missing or unread evidence needed for this rubric requires unresolved' in prompt
