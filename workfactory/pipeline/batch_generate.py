"""Matched synthetic seeds, independent model-specific construction and teachers.

Uses the existing WorkFactory reproduction contracts and capability broker.
Every attempt is retained; final candidates are raw traces, not tokenized SFT.
"""
import argparse
import copy
import fcntl
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from workfactory.pipeline.contracts import ROOT
from workfactory.sources.source_artifacts import stage_reuse, verify_reuse
from workfactory.pipeline.continue_environment import accepted, accepted_review, prefixed
from workfactory.pipeline.environment_pilot import environment, checks
from workfactory.clients.pilot import load_config, read_json, run_stage, save, TransientAPIError
from workfactory.runtime.tool_runtime import inventory, run_agent
from workfactory.pipeline.pipeline_config import load_policy, source_cases, stage_config, apply_model_fallback
from workfactory.runtime.preflight import check_runtime


def cases(policy=None):
    return source_cases(policy or load_policy())


ROUTES = ('occupation', 'skill', 'deliverable', 'mixed')
STAGE_ROUTES = {'01a_occupation': 'occupation', '01b_skill': 'skill', '01c_deliverable': 'deliverable'}


class StageRejected(Exception):
    pass


def update(folder, **fields):
    p=folder/'status.json'
    state=read_json(p) if p.exists() else {}
    state.update(fields, updated_at=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()))
    tmp=p.with_suffix('.tmp');save(tmp,state);tmp.replace(p)


def text_stage(stage, inputs, folder, config):
    config=stage_config(config,stage)
    full_intent = stage in ('01a_occupation','01b_skill','01c_deliverable','02_intent_review')
    if full_intent:
        from workfactory.sources.source_artifacts import full_text_inputs
        inputs = full_text_inputs(inputs)
    existing=folder/stage
    for cached in [existing,*sorted(folder.glob(f'{stage}-retry-*/{stage}'))]:
        if (cached/'validation.json').exists():
            valid=read_json(cached/'validation.json')
            if valid['format_and_contract_pass'] and valid['status']=='ok':
                if full_intent and (not (cached/'input.json').exists() or read_json(cached/'input.json') != inputs):
                    raise ValueError('Cached intent input differs or predates full-text access; use a new output directory')
                return read_json(cached/'parsed.json')['result']
    dest=folder
    if existing.exists():
        for n in range(1,100):
            dest=folder/f'{stage}-retry-{n:02d}'
            if not dest.exists():dest.mkdir();break
    validation,result=run_stage(stage,inputs,dest,config,int(config.get('MAX_OUTPUT_TOKENS',65536)))
    if result is None:raise StageRejected(stage+' rejected '+json.dumps(validation['errors'],ensure_ascii=False))
    return result


def agent(stage, inputs, root, folder, config, writable=()):
    config=stage_config(config,stage)
    parent=folder.parent;pointer=parent/(stage+'_active.json')
    active=Path(read_json(pointer)['path']) if pointer.exists() else folder
    if (active/'validation.json').exists() and read_json(active/'validation.json')['pass']:
        cached=read_json(active/'parsed.json')
        if accepted(cached):return cached
    resume=None
    if active.exists():
        requests=sorted(active.glob('[0-9]*-request.json'),key=lambda f:int(f.name.split('-')[0]))
        if not requests:raise RuntimeError('Stage has no recoverable request '+str(active))
        last=requests[-1]
        if last.with_name(last.name.replace('request','response')).exists():
            raise RuntimeError('Interrupted stage has a response requiring tool-state audit '+str(active))
        resume=read_json(last)['messages']
        for n in range(1,100):
            resumed=parent/f'{stage}-resume-{n:02d}'
            if not resumed.exists():active=resumed;break
    save(pointer,{'path':str(active),'resumed_from_messages':resume is not None})
    update(parent,stage=stage,stage_directory=str(active))
    result=run_agent(stage,inputs,root,active,config,writable,
        max_turns=config.get('_POLICY',{}).get('max_agent_turns',250),resume_messages=resume)
    if not accepted(result):raise StageRejected(stage+' rejected; inspect '+str(folder))
    return result


def solver_inputs(case, env):
    return {'task_id':case['task_id'],'environment':env,'workspace':{
        'root':'/task','read_only_inputs':['REQUEST.txt','inputs'],'output_directory':'outputs'}}


def materialize(case, plan, folder, config):
    """Retry construction under the SAME plan; retain every failed build."""
    retries=config.get('_POLICY',{}).get('initial_build_retries',3)
    for index in range(retries+1):
        step=folder/f'materialization-sources-{index:02d}' if case.get('source_metadata',{}).get('mixed_inputs') else folder/f'materialization-{index:02d}'
        step.mkdir(exist_ok=True)
        if (step/'rejected.json').exists():continue
        root=step/'environment';root.mkdir(exist_ok=True)
        sources=step/'construction_sources';sources.mkdir(exist_ok=True)
        manifest=[]
        for i,material in enumerate(case.get('source_materials',[])):
            name=f'source-{i:02d}.json';save(sources/name,material)
            entry={'source_id':material['source_id'],'metadata_and_text':'/sources/'+name}
            snapshot=material.get('snapshot')
            if snapshot and Path(snapshot).is_file():
                raw=Path(snapshot);suffix='.pdf' if raw.read_bytes().startswith(b'%PDF-') else raw.suffix or '.bin'
                target=sources/(f'source-{i:02d}'+suffix);shutil.copyfile(raw,target)
                entry['original_file']='/sources/'+target.name
            manifest.append(entry)
        build_config={**config,'_CONSTRUCTION_SOURCES':str(sources.resolve())}
        try:
            reused=stage_reuse(plan,case.get('source_materials',[]),root)
            save(step/'reuse_manifest.json',reused)
            agent('04_build',{'task_id':case['task_id'],'plan':plan,'constraints':case['constraints'],
                'workspace':{'root':'/task','writable_paths':['inputs','REQUEST.txt'],
                             'reference_directory':'/task/inputs','request_path':'/task/REQUEST.txt','construction_source_manifest':manifest,'construction_sources_policy':'Read-only /sources is only available to the builder. Read actual source JSON or original files before reuse/adapt. It is not copied to solver workspaces.'}},
                  root,step/'04_build',build_config,('inputs','REQUEST.txt'))
            if not verify_reuse(reused,root):
                raise StageRejected('Reused source file was modified during construction')
            program=checks(root,plan);save(step/'program_checks.json',program)
            if not program['exact_file_set'] or not program['nonempty'] or not program['format_match']:
                raise StageRejected('Construction file checks failed')
            review=agent('05_construction_review',{'task_id':case['task_id'],'plan':plan,
                'environment':environment(root,plan),'program_checks':program},root,step/'05_construction_review',config)
            if not accepted_review(review):raise StageRejected('Construction semantic review failed')
            return root
        except StageRejected as exc:
            save(step/'rejected.json',{'reason':str(exc),'plan_preserved':True})
    raise StageRejected('Initial materialization exhausted under unchanged intent and plan')


def last_plan(folder):
    """Latest saved plan version and open review issues of the most recent 03 run in this attempt."""
    runs=sorted(p for p in Path(folder).glob('03_plan*') if (p/'03_plan').is_dir() or p.name=='03_plan')
    for run in reversed(runs):
        root=run if run.name=='03_plan' and not (run/'03_plan').is_dir() else run/'03_plan'
        versions=sorted(root.glob('plan_v*.json'))
        if versions:
            pending=read_json(root/'validation.json').get('pending_issues',[]) if (root/'validation.json').exists() else []
            return {'plan':read_json(versions[-1]),'pending_issues':pending,'source':str(versions[-1])}
    return None


SEGMENTS = ('environment', 'probe', 'teacher')


def split_stages(case, folder, config):
    """Segment 1: entry to the task package (intent, plan, environment, construction review)."""
    base={k:case[k] for k in ('task_id','source_materials','constraints')}
    for stage in (case['stage'],'02_intent_review','03_plan'):
        update(folder,stage=stage)
        if stage==case['stage']:intent=text_stage(stage,base,folder,config)
        elif stage=='02_intent_review':
            review=text_stage(stage,{**base,'intent':intent},folder,config)
            if review['verdict']!='pass':raise StageRejected('intent review failed')
        else:
            plan_inputs={'task_id':case['task_id'],'intent':intent,'source_materials':case['source_materials'],'constraints':case['constraints']}
            for resume in range(int(config.get('_POLICY',{}).get('plan_resume_rounds',1))+1):
                try:plan=text_stage(stage,plan_inputs,folder,config);break
                except StageRejected:
                    seed=last_plan(folder)
                    if resume==int(config.get('_POLICY',{}).get('plan_resume_rounds',1)) or seed is None:raise
                    config={**config,'_PLAN_RESUME':seed}
    save(folder/'01_intent.json',intent)
    save(folder/'initial_plan.json',plan)
    root=materialize(case,plan,folder,config)
    from workfactory.exports.harbor_export import ensure_task
    harbor_task=folder/'harbor'/case['task_id']
    ensure_task(case['task_id'],root,harbor_task)
    update(folder,segment='environment',environment_ready=True,plan_path=str(folder/'initial_plan.json'),
           intent_path=str(folder/'01_intent.json'),environment_path=str(root),harbor_task=str(harbor_task),harbor_verifier='pending')
    return root,plan


def probe_segment(case, root, plan, folder, config):
    """Segment 2: environment cleanliness. Reports findings; it does not gate the task package."""
    probe_root=folder/'probe_workspace'
    if not probe_root.exists():shutil.copytree(root,probe_root)
    probe=agent('06_probe',solver_inputs(case,environment(root,plan)),probe_root,folder/'06_probe',config,('outputs',))
    blockers=[f for f in probe['result']['findings'] if f['severity']=='blocker']
    update(folder,segment='probe',environment_clean=not blockers,completion=probe['result']['completion'],
           probe_findings=probe['result']['findings'])
    return probe


def teacher_segment(case, root, plan, folder, config):
    """Segment 3: teacher execution on the frozen environment."""
    status=read_json(folder/'status.json') if (folder/'status.json').exists() else {}
    if config.get('_POLICY',{}).get('require_clean_environment') and not status.get('environment_clean'):
        raise StageRejected('environment not marked clean; finish the probe segment first')
    teacher_root=folder/'teacher_workspace'
    if not teacher_root.exists():shutil.copytree(root,teacher_root)
    teacher=agent('09_teacher',solver_inputs(case,environment(root,plan)),teacher_root,folder/'09_teacher',config,('outputs',))
    for name in teacher['result']['deliverables']:
        file=(teacher_root/name.removeprefix('/task/')).resolve()
        if not file.is_relative_to((teacher_root/'outputs').resolve()) or not file.is_file() or not file.stat().st_size:
            raise StageRejected('missing or invalid teacher deliverable '+name)
    teacher_pointer=folder/'09_teacher_active.json'
    teacher_log=read_json(teacher_pointer)['path'] if teacher_pointer.exists() else str(folder/'09_teacher')
    subprocess.run([sys.executable,'-m','workfactory.exports.export_trace',teacher_log,'--output',str(folder/'trajectory.json')],check=True)
    update(folder,segment='teacher',teacher_directory=str(teacher_root),trajectory=str(folder/'trajectory.json'),
           deliverables=teacher['result']['deliverables'])
    return str(folder/'trajectory.json')


def attempt(case, folder, config, segment='all'):
    if segment=='environment':
        return split_stages(case,folder,config)[0]
    if segment!='all':
        status=read_json(folder/'status.json') if (folder/'status.json').exists() else {}
        if not status.get('environment_ready'):raise StageRejected('run the environment segment first')
        root,plan=Path(status['environment_path']),read_json(status['plan_path'])
        if segment=='probe':return probe_segment(case,root,plan,folder,config)
        return teacher_segment(case,root,plan,folder,config)
    root,plan=split_stages(case,folder,config)
    intent=read_json(folder/'01_intent.json')
    initial_root=root
    original=environment(root,plan)
    repair_limit=config.get('_POLICY',{}).get('repair_rounds',3)
    for round_no in range(repair_limit+1):
        step=folder if round_no==0 else folder/f'repair-{round_no}'
        program=checks(root,plan);save(step/'program_checks.json',program)
        if not program['exact_file_set'] or not program['nonempty'] or not program['format_match']:raise StageRejected('file checks failed')
        env=environment(root,plan)
        if round_no:
            review=agent('05_construction_review',{'task_id':case['task_id'],'plan':plan,'environment':env,'program_checks':program},root,step/'05_construction_review',config)
            if not accepted_review(review):raise StageRejected('construction review failed')
            comparison=step/'comparison';comparison.mkdir(exist_ok=True)
            if not (comparison/'original').exists():shutil.copytree(initial_root,comparison/'original')
            if not (comparison/'revised').exists():shutil.copytree(root,comparison/'revised')
            preserved=agent('08_preservation_review',{'task_id':case['task_id'],'original_intent':intent,'initial_plan':plan,
                'original_environment':prefixed(original,'original'),'revised_environment':prefixed(env,'revised'),
                'repair_report':repair['result'],'program_checks':program},comparison,step/'08_preservation_review',config)
            if not accepted_review(preserved):raise StageRejected('preservation failed')
        probe=probe_segment(case,root,plan,step,config)
        blockers=[f for f in probe['result']['findings'] if f['severity']=='blocker']
        if not blockers:
            if probe['result']['completion']!='complete':raise StageRejected('probe incomplete without environment blocker')
            break
        if round_no==repair_limit:raise StageRejected('repair rounds exhausted')
        next_step=folder/f'repair-{round_no+1}';next_step.mkdir(exist_ok=True)
        repaired=next_step/'environment'
        if not repaired.exists():shutil.copytree(root,repaired)
        repair=agent('07_repair',{'task_id':case['task_id'],'original_intent':intent,'initial_plan':plan,
            'constraints':case['constraints'],'environment':env,'probe_report':probe['result'],
            'workspace':{'root':'/task','writable_paths':['REQUEST.txt','inputs']}},repaired,next_step/'07_repair',config,('inputs','REQUEST.txt'))
        root=repaired
    return teacher_segment(case,root,plan,folder,config)


def models_served(folder):
    """Which models actually produced outputs in this task, primary first."""
    seen=[]
    for path in sorted(Path(folder).glob('attempt-*/*/validation.json'))+sorted(Path(folder).glob('attempt-*/*/*/validation.json')):
        try:item=read_json(path)
        except Exception:continue
        model=item.get('returned_model') or item.get('model')
        if model and model not in seen:seen.append(model)
    return seen


def transport_retries(config, call, dest=None):
    """Source preparation is network-bound too; retry transport faults instead of failing the task."""
    limit=int(config.get('_POLICY',{}).get('throttle_case_retries',8))
    for attempt in range(limit+1):
        try:return call()
        except (TransientAPIError,urllib.error.URLError,ConnectionError,TimeoutError) as exc:
            if attempt==limit:raise
            wait=min(30*(attempt+1),300)
            if dest is not None:update(dest,state='retry_pending',reason='transport paused: '+str(exc)[:120])
            print(json.dumps({'transport_retry':attempt+1,'wait_seconds':wait,'error':str(exc)[:160]},ensure_ascii=False),flush=True)
            time.sleep(wait)


def run_case(case, model_dir, config, max_attempts=3, segment='all'):
    dest=model_dir/case['task_id'];dest.mkdir(parents=True,exist_ok=True)
    if (dest/'seed.json').exists() and read_json(dest/'seed.json')!=case:
        raise ValueError('Task configuration changed; use a new output directory to preserve prior attempts')
    finished={'all':'candidate_complete','environment':'environment_ready','probe':'probe_complete','teacher':'candidate_complete'}[segment]
    if (dest/'status.json').exists() and read_json(dest/'status.json').get('state')==finished:return
    save(dest/'seed.json',case)
    # Four routes. occupation uses its own material; skill recalls related skills around an anchor;
    # deliverable acquires one real artifact; mixed adds recalled skills and an artifact to an occupation.
    route = case.get('source_metadata', {}).get('route') or STAGE_ROUTES[case['stage']]
    if route not in ROUTES:
        raise ValueError('Unknown source route ' + str(route) + ' for ' + case['task_id'])
    discovery = config.get('_POLICY', {}).get('skill_discovery', {})
    meta = case.get('source_metadata', {})
    recall = route == 'mixed' or (route == 'skill' and meta.get('anchor_skill_id'))
    if recall and not discovery.get('enabled'):
        raise ValueError(route + ' route requires skill_discovery and the local skill index; no substitute source is used')
    if recall and not meta.get('skill_discovery'):
        from workfactory.sources.skills_discovery import enrich_skills, DiscoveryRejected
        from workfactory.sources.source_artifacts import full_text_inputs
        update(dest, state='discovering_skills', model=config['OPENAI_MODEL'], pid=os.getpid())
        try:
            case = transport_retries(config, lambda: enrich_skills(full_text_inputs(case), dest/'skill_discovery', stage_config(config, case['stage'])), dest)
        except DiscoveryRejected as exc:
            update(dest, state='rejected', reason=str(exc))
            return
        except Exception as exc:
            update(dest, state='error', reason=str(exc).replace(config['OPENAI_API_KEY'], '[REDACTED]'))
            raise
    fetch = None
    if route == 'mixed' and config.get('_POLICY',{}).get('external_retrieval'):
        from workfactory.sources.source_retrieval import enrich_case as fetch
    elif route == 'deliverable' and (meta.get('deliverable_search') or meta.get('deliverable_url')):
        from workfactory.sources.source_retrieval import deliverable_case as fetch
    if fetch:
        update(dest,state='retrieving_sources',model=config['OPENAI_MODEL'],pid=os.getpid())
        try:case=transport_retries(config,lambda: fetch(case,dest/'source_retrieval',config),dest)
        except Exception as exc:
            update(dest,state='error',reason=str(exc).replace(config['OPENAI_API_KEY'],'[REDACTED]'))
            raise
    for n in range(1,max_attempts+1):
        folder=dest/f'attempt-{n:02d}'
        if folder.exists():
            state=read_json(folder/'status.json') if (folder/'status.json').exists() else {}
            if state.get('state')=='rejected':continue
        else:folder.mkdir()
        update(dest,state='running',model=config['OPENAI_MODEL'],attempt=n,pid=os.getpid())
        try:
            result=attempt(case,folder,config,segment)
            models_used=models_served(folder)
            if segment=='environment':
                update(dest,state='environment_ready',models_used=models_used,harbor_task=str(folder/'harbor'/case['task_id']),harbor_verifier='pending',
                       plan_path=str(folder/'initial_plan.json'),
                       **({'environment_path':read_json(folder/'status.json')['environment_path']} if (folder/'status.json').exists() else {}))
                return
            if segment=='probe':
                update(dest,state='probe_complete',models_used=models_used,environment_clean=result['result']['completion']=='complete' and not [f for f in result['result']['findings'] if f['severity']=='blocker'],
                       probe_findings=result['result']['findings'],training_ready=False)
                return
            saved=read_json(folder/'status.json') if (folder/'status.json').exists() else {}
            update(dest,state='candidate_complete',models_used=models_used,trajectory=result,
                   harbor_task=str(folder/'harbor'/case['task_id']),harbor_verifier='pending',
                   manual_acceptance='pending',training_ready=False,
                   **({'environment_clean':saved.get('environment_clean')} if 'environment_clean' in saved else {}))
            return
        except StageRejected as exc:
            update(folder,state='rejected',reason=str(exc));update(dest,state='retry_pending',reason=str(exc))
        except (TransientAPIError, urllib.error.URLError) as exc:
            # Proxy or gateway outages are transport faults, not task failures.
            # Provider throttling is not a task failure: wait and redo this attempt.
            update(folder,state='retry_pending',reason='provider throttled '+str(exc))
            retries=read_json(dest/'status.json').get('throttle_retries',0)+1
            update(dest,state='retry_pending',reason='transport paused: '+str(exc)[:120],throttle_retries=retries)
            if retries>int(config.get('_POLICY',{}).get('throttle_case_retries',8)):raise
            time.sleep(min(60*retries,600))
            continue
        except Exception as exc:
            update(folder,state='error',reason=str(exc).replace(config['OPENAI_API_KEY'],'[REDACTED]'))
            update(dest,state='error',reason=str(exc).replace(config['OPENAI_API_KEY'],'[REDACTED]'))
            raise
    update(dest,state='needs_review',reason=f'{max_attempts} attempts retained; inspect original failures')


def teacher_case(case, model_dir, config, max_attempts=3):
    """Segment 3 on a finished task package. Teacher state lives in teacher_status.json,
    so the segment-1 record (status.json) is never rewritten and both segments can share
    one output directory. Each try gets a fresh workspace; failed tries are retained."""
    dest=model_dir/case['task_id'];status_path=dest/'status.json'
    if not status_path.exists():return 'not_ready'
    status=read_json(status_path)
    if status.get('state')!='environment_ready':return 'not_ready'
    record=dest/'teacher_status.json'
    def mark(**fields):
        state=read_json(record) if record.exists() else {}
        state.update(fields,updated_at=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()))
        tmp=record.with_suffix('.tmp');save(tmp,state);tmp.replace(record)
    if record.exists() and read_json(record).get('state')=='teacher_complete':return 'teacher_complete'
    folder=Path(status['plan_path']).parent
    root,plan=Path(status['environment_path']),read_json(status['plan_path'])
    for n in range(1,max_attempts+1):
        run=folder/f'teacher-{n:02d}'
        if run.exists():
            if (read_json(run/'status.json') if (run/'status.json').exists() else {}).get('state') in ('rejected','error'):continue
        else:run.mkdir()
        mark(state='teacher_running',model=config['OPENAI_MODEL'],attempt=n,pid=os.getpid())
        while True:
            try:
                trajectory=teacher_segment(case,root,plan,run,config)
                served=[]
                for path in sorted(run.glob('09_teacher*/*-response.json')):
                    try:model=read_json(path).get('served_by')
                    except Exception:continue
                    if model and model not in served:served.append(model)
                mark(state='teacher_complete',attempt=n,trajectory=trajectory,teacher_directory=str(run),
                     deliverables=read_json(run/'status.json').get('deliverables',[]),models_used=served,
                     manual_acceptance='pending',training_ready=False)
                return 'teacher_complete'
            except (TransientAPIError, urllib.error.URLError) as exc:
                # Throttling and transport faults are not teacher failures: wait and resume this try.
                retries=(read_json(record).get('throttle_retries',0) if record.exists() else 0)+1
                mark(state='teacher_retry_pending',reason='transport paused: '+str(exc)[:120],throttle_retries=retries)
                if retries>int(config.get('_POLICY',{}).get('throttle_case_retries',8)):
                    mark(state='teacher_error',reason='transport retries exhausted: '+str(exc)[:160]);return 'teacher_error'
                time.sleep(min(60*retries,600))
            except Exception as exc:
                reason=(type(exc).__name__+' '+str(exc)).replace(config['OPENAI_API_KEY'],'[REDACTED]')[:400]
                update(run,state='rejected' if isinstance(exc,StageRejected) else 'error',reason=reason)
                mark(state='teacher_retry_pending',attempt=n,reason=reason)
                break
    mark(state='teacher_failed',reason=f'{max_attempts} teacher tries retained; inspect teacher-NN directories')
    return 'teacher_failed'


def run_teacher_batch(a, config, policy, batch_cases, dest):
    """Teacher runs beside a live segment-1 batch: own lock, own batch record, no seed or config rewrite."""
    lock_handle=(dest/'teacher.lock').open('a+')
    try:fcntl.flock(lock_handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:raise RuntimeError('existing teacher batch for this output')
    summary=dest/'teacher_batch_status.json'
    try:
        ready=[c for c in batch_cases if (dest/c['task_id']/'status.json').exists()
               and read_json(dest/c['task_id']/'status.json').get('state')=='environment_ready']
        if a.limit:ready=ready[:a.limit]
        save(summary,{'state':'running','model':a.model,'pid':os.getpid(),'ready':len(ready),'cases':len(batch_cases),
                      'updated_at':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())})
        def one(case):
            try:return teacher_case(case,dest,config,a.max_attempts)
            except Exception as exc:
                print(json.dumps({'task_id':case['task_id'],'recoverable_case_error':str(exc).replace(config['OPENAI_API_KEY'],'[REDACTED]')},ensure_ascii=False),flush=True)
                return 'teacher_error'
        with ThreadPoolExecutor(a.workers or policy['task_workers']) as pool:
            results=list(pool.map(one,ready))
        counts={k:results.count(k) for k in sorted(set(results))}
        done=counts.get('teacher_complete',0)
        # Failed tasks have used every try, so only transport-level errors justify another round.
        again=counts.get('teacher_error',0)
        save(summary,{'state':'complete' if not again else 'needs_another_round','model':a.model,'ready':len(ready),
                      'cases':len(batch_cases),'completed':done,'results':counts,
                      'updated_at':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())})
        print(json.dumps({'teacher_round':counts,'ready':len(ready),'cases':len(batch_cases)}),flush=True)
        if again or len(ready)<len(batch_cases) and a.wait_for_environment:raise SystemExit(2)
    finally:lock_handle.close()


def main():
    p=argparse.ArgumentParser();p.add_argument('--config',required=True);p.add_argument('--output',required=True)
    p.add_argument('--model',required=True);p.add_argument('--workers',type=int)
    p.add_argument('--pipeline-config',default=str(ROOT/'config/pipeline.json'))
    p.add_argument('--max-attempts',type=int,default=3)
    p.add_argument('--segment',choices=('all','environment','probe','teacher'),default='all',
                   help='environment 从入口做到构建审查并产出任务包；probe 只跑探针；teacher 只跑教师')
    p.add_argument('--limit',type=int,help='teacher 段只跑前 N 个已就绪任务，用于试跑')
    p.add_argument('--wait-for-environment',action='store_true',help='teacher 段：还有任务包未就绪时以非零退出，便于外层循环下一轮接着跑')
    a=p.parse_args();config=load_config(a.config);config['OPENAI_MODEL']=a.model
    policy=load_policy(a.pipeline_config);config['_POLICY']=policy
    check_runtime(policy)
    config['API_MAX_CONCURRENCY']=str(policy['api_max_concurrency'])
    config['API_LIMIT_SCOPE']=policy.get('api_limit_scope','model')
    config=apply_model_fallback(config,policy)
    batch_cases=cases(policy)
    if policy['external_retrieval']:
        if policy.get('retrieval',{}).get('backend')!='responses_web_search' or not (policy['retrieval'].get('model') or config.get('OPENAI_API_MODE')=='responses'):
            raise ValueError('Configure Responses web search before enabling external_retrieval')
    config.setdefault('MAX_OUTPUT_TOKENS','65536')
    config.setdefault('STREAM_RESPONSES','1')
    config.setdefault('TRANSPORT_ATTEMPTS','3')
    dest=Path(a.output).resolve()/a.model;dest.mkdir(parents=True,exist_ok=True)
    config['_SKILL_USAGE']=str(dest/'skill_usage.json')
    config['_FAILOVER_LOG']=str(dest/'model_failover.jsonl')
    if a.segment=='teacher':
        if not (dest/'pipeline_config.json').exists():raise ValueError('No segment-1 output in '+str(dest))
        config['_FAILOVER_LOG']=str(dest/'teacher_model_failover.jsonl')
        if policy.get('require_clean_environment'):raise ValueError('require_clean_environment is set; this run skips the probe segment')
        return run_teacher_batch(a,config,policy,batch_cases,dest)
    lock=dest/'batch.lock'
    lock_handle=lock.open('a+')
    try:fcntl.flock(lock_handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:raise RuntimeError('existing batch process for this output')
    lock_handle.seek(0);lock_handle.truncate();lock_handle.write(str(os.getpid()));lock_handle.flush()
    snapshot=dest/'pipeline_config.json'
    if snapshot.exists() and read_json(snapshot)!=policy:
        lock_handle.close()
        raise ValueError('Pipeline configuration changed; use a new output directory')
    save(snapshot,policy)
    save(dest/'seeds.json',batch_cases);update(dest,state='running',model=a.model,pid=os.getpid(),target=len(batch_cases))
    try:
        def one_case(case):
            try:run_case(case,dest,config,a.max_attempts,a.segment)
            except Exception as exc:
                print(json.dumps({'task_id':case['task_id'],'recoverable_case_error':str(exc).replace(config['OPENAI_API_KEY'],'[REDACTED]')},ensure_ascii=False),flush=True)
        with ThreadPoolExecutor(a.workers or policy['task_workers']) as pool:
            list(pool.map(one_case,batch_cases))
        states={c['task_id']:read_json(dest/c['task_id']/'status.json') for c in batch_cases}
        finished={'all':'candidate_complete','environment':'environment_ready','probe':'probe_complete','teacher':'candidate_complete'}[a.segment]
        count=sum(x['state']==finished for x in states.values())
        update(dest,state='candidates_complete' if count==len(batch_cases) else 'needs_review',completed=count,tasks=states)
        if count!=len(batch_cases):raise SystemExit(2)
    except Exception as exc:
        update(dest,state='error',reason=str(exc).replace(config['OPENAI_API_KEY'],'[REDACTED]'));raise
    finally:lock_handle.close()


if __name__=='__main__':main()
