"""Bridge controller checkpoints to existing site-specific completion validators."""
import json, subprocess, shutil
import hashlib
import os
import tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1].parent/'application-workspace'
GATE=ROOT/'automation/scripts/platform_completion_gate.js'
NODE=shutil.which('node') or str(Path.home()/'.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node.exe')

SITE_ONLY = "Use the approved document and verify the saved result."


def check_executor_configs(release):
    for row in release.get('companies', []):
        if not isinstance(row, dict) or row.get('platform') not in ('saramin', 'jobkorea'):
            continue
        config = row.get('executorConfig')
        if not isinstance(config, dict) or not config.get('path'):
            raise ValueError(f"{row.get('company')}: missing approved executorConfig")
        path = Path(config['path'])
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != config.get('sha256'):
            raise ValueError(f"{row.get('company')}: stale executorConfig")
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict) or data.get('company') != row.get('company'):
            raise ValueError(f"{row.get('company')}: invalid executorConfig")
        if row['platform'] == 'saramin':
            from urllib.parse import parse_qs, urlsplit
            ids = parse_qs(urlsplit(data.get('posting', {}).get('url', '')).query).get('rec_idx')
            valid = data.get('platform') == 'saramin' and ids == [str(row['postingId'])] and all(data.get(k) for k in ('inputBinding','approval','artifacts'))
        else:
            valid = str(data.get('postingId')) == str(row['postingId']) and bool(data.get('fields'))
        if not valid:
            raise ValueError(f"{row.get('company')}: executorConfig target or inputs mismatch")

def environment(manifest, company):
    try: data=json.loads(Path(manifest).read_text(encoding='utf-8-sig'))
    except (ValueError,OSError) as exc: return {'ready':False,'category':'MANIFEST_UNREADABLE','detail':str(exc)}
    rows=[r for r in data.get('companies',[]) if isinstance(r,dict) and r.get('company')==company]
    if len(rows)!=1 or rows[0].get('platform')!='saramin' or not rows[0].get('resumeId'):
        return None
    target='https://www.saramin.co.kr/zf_user/member/resume-manage/edit?res_idx='+str(rows[0]['resumeId'])
    try:
        r=subprocess.run([NODE,str(ROOT/'automation/scripts/saramin_environment.js'),target],capture_output=True,text=True,encoding='utf-8',timeout=25)
        return json.loads(r.stdout)
    except Exception as exc:
        return {'ready':False,'category':'READINESS_UNKNOWN','detail':str(exc)}

class CompletionRejected(ValueError):
    """A verified result failed the site completion contract."""

def preserve_approved_pdf(binding, source):
    content = Path(source).read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if digest != binding['sha256'] or not content.startswith(b'%PDF-'):
        raise CompletionRejected('approved PDF bytes do not match release')
    directory = ROOT / 'outputs' / '.approved-pdf'
    directory.mkdir(exist_ok=True)
    target = directory / (digest + '.pdf')
    if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
        return target
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        tmp.write(content)
    os.replace(tmp.name, target)
    return target

def verify(manifest, company, paths):
    data=json.loads(Path(manifest).read_text(encoding='utf-8-sig'))
    rows=[r for r in data.get('companies',[]) if isinstance(r,dict) and r.get('company')==company]
    if len(rows)!=1:
        raise CompletionRejected('platform completion: exact company platform binding required')
    target=dict(rows[0])
    if target.get('platform') not in ('saramin','jobkorea'):
        raise CompletionRejected('platform completion: unsupported platform')
    target.setdefault('portfolio',data.get('portfolio'))
    binding = target.get('portfolio') or {}
    digest = binding.get('sha256', '')
    if len(digest) == 64 and all(c in '0123456789abcdef' for c in digest) and target.get('platform') == 'jobkorea':
        snapshot = ROOT / 'outputs' / '.approved-pdf' / (digest + '.pdf')
        if snapshot.is_file():
            target['portfolio'] = dict(binding, path=str(snapshot))
    node=NODE
    if not node: raise CompletionRejected('platform completion: Node runtime unavailable')
    result=subprocess.run([node,str(GATE)],input=json.dumps({'target':target,'paths':list(paths)}),text=True,encoding='utf-8',capture_output=True,timeout=30)
    try: verdict=json.loads(result.stdout)
    except ValueError: raise CompletionRejected('platform completion: invalid validator output')
    if result.returncode or verdict.get('valid') is not True:
        raise CompletionRejected('platform completion: '+str(verdict.get('errors')))
    return verdict


def verify_release(paths, *, job=None, generation=None, turn=None, stage=None):
    """New final-review executions must bind editorial review to delivered text.
    Never reopens historical jobs or mutates their artifacts.
    """
    manifests=[Path(p) for p in paths if Path(p).name=='release-manifest.json']
    if len(manifests)!=1:
        raise ValueError('final-review requires one existing release-manifest.json')
    if job is not None:
        import hashlib, re
        data=json.loads(manifests[0].read_text(encoding='utf-8-sig'))
        check_executor_configs(data)
        if (data.get('job'),data.get('generation'),data.get('turn')) != (job,generation,turn):
            raise ValueError('release job/generation/turn mismatch')
        if data.get('finalSubmit') is not False or data.get('webSaved',False) is not False:
            raise ValueError('invalid release execution scope')
        auth=data.get('authorization')
        task=stage.get('task','')
        pins=re.findall(r'(?i)([a-z]:[\\/][^\r\n]*?authorization\.json)\s+SHA256\s+([0-9a-f]{64})',task)
        if pins or auth:
            if not isinstance(auth,dict): raise ValueError('release authorization missing')
            path=Path(auth['path']).resolve(strict=True)
            raw=path.read_bytes()
            digest=hashlib.sha256(raw).hexdigest()
            if digest!=auth.get('sha256') or (pins and not any(Path(p).resolve()==path and h.lower()==digest for p,h in pins)):
                raise ValueError('release authorization binding mismatch')
            scope=json.loads(raw).get('companies')
            if isinstance(scope,list) and scope and all(isinstance(x,dict) and 'postingId' in x and 'company' in x for x in scope):
                pairs=lambda rows: sorted((str(x['postingId']),x['company']) for x in rows)
                if pairs(scope)!=pairs(data.get('companies',[])): raise ValueError('release company scope mismatch')
    result=subprocess.run([NODE,str(ROOT/'automation/scripts/final_source_gate.js'),
                           '--folder',str(manifests[0].parent),'--submission'],
                          capture_output=True,text=True,encoding='utf-8',timeout=30)
    try: verdict=json.loads(result.stdout)
    except ValueError: raise ValueError('submission gate returned invalid output: '+result.stderr[:500])
    if result.returncode or verdict.get('status')!='READY_FOR_RENDER':
        raise ValueError('submission release blocked: '+str(verdict.get('errors')))
    if job is not None:
        for row in data.get('companies', []):
            if row.get('platform') == 'jobkorea':
                preserve_approved_pdf(row['portfolio'], row['portfolio']['path'])
    return verdict


def verify_draft(paths, required=False):
    """Check author-owned recommendation records before accepting delivery.

    This is a finish-time check only, never a historical reconciliation check.
    It does not demand the successor reviewer's verdict.
    """
    records=[Path(p) for p in paths if Path(p).name=='source-review-draft.json']
    if not required and not records:
        return {'status':'NOT_APPLICABLE'}
    if len(records)!=1:
        raise ValueError('draft requires one source-review-draft.json')
    result=subprocess.run([NODE,str(ROOT/'automation/scripts/source_review.js'),
                           '--draft',str(records[0])],
                          capture_output=True,text=True,encoding='utf-8',timeout=30)
    try: verdict=json.loads(result.stdout)
    except ValueError: raise ValueError('draft preflight invalid output: '+result.stderr[:500])
    if result.returncode or verdict.get('status')!='DRAFT_RECORD_VALID':
        raise ValueError('draft record blocked: '+str(verdict.get('errors')))
    return verdict
