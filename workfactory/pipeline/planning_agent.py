"""Free agentic stage 03 with version-bound review and fail-closed submission."""
import copy
import json
import time
from pathlib import Path
from workfactory.clients.pilot import complete
from workfactory.pipeline.contracts import PLAN, output_errors, ROOT
from workfactory.sources.source_artifacts import artifacts, read_source, search_source, binding_errors


def save(p, x):
    p.write_text(json.dumps(x, ensure_ascii=False, indent=2) + '\n')


REVIEW_PROMPT = """独立审核03规划，不要求04实际文件存在。检查意图、必要前提、来源、答案泄漏、格式、依赖、公式单位、时间范围、薪资口径和跨载体一致性。允许业务合理的重复、重叠、旧版本。会改变计算结果、影响核对或迫使求解者猜测的歧义均是必须修复的问题，不能降为advisory。已有原文件要逐项评估其作为参考输入的业务价值；不得因摘录不完整直接认定只能合成。检查reuse/adapt的来源绑定及当前任务与历史交付物的边界。纯措辞或美观建议放suggestions，不阻断提交。修复必须落实到对应nodes及construction_spec，并保持user_request与文件规划一致，不能只加笼统优先条款掩盖错误。
只返回JSON，字段 verdict(pass或fail)、issues、closures、suggestions。issues每项包含id、description、evidence三个非空字符串，包含所有仍未解决和新发现的实质问题，沿用旧问题id。closures对previous_issues逐项返回id、status(resolved或open)、evidence，证据引用当前计划中的节点及具体修订内容。旧问题不能静默省略；只有issues为空且全部旧问题有确切修复证据才返回pass。"""

FIRST_ROUND = '这是第1轮审核，尽量一次性完整列出全部实质问题，便于集中修订。'
LATER_ROUND = ('这是第{round}轮审核。重点核对两件事。一，对previous_issues逐项确认是否修复。二，检查changed_since_last_review列出的改动是否引入新的矛盾。'
               '不必重新普查未改动的部分，但审核中新发现的任何会改变计算结果、使任务无法完成、泄漏答案或迫使求解者猜测的问题，仍然必须写入issues并阻断提交，不能因为前几轮没提过就放过。'
               '纯措辞、美观和不影响结果的细节写入suggestions。')
LIST_FIELDS = ('nodes', 'carriers', 'reference_files', 'deliverable_requirements')


def apply_patch(plan, args):
    """Edit plan items by id so one fix does not require re-emitting every node."""
    plan = copy.deepcopy(plan)
    known = {'user_request', 'upsert', 'remove', 'set_relations', 'remove_relation_targets'}
    if not args or set(args) - known:
        raise ValueError('patch_plan accepts only ' + ', '.join(sorted(known)))
    for key in ('upsert', 'remove'):
        if args.get(key) is not None and not isinstance(args[key], dict):
            raise ValueError('patch_plan ' + key + ' must be an object keyed by field name ('
                             + ', '.join(LIST_FIELDS) + '), not a ' + type(args[key]).__name__
                             + '; send {"' + LIST_FIELDS[0] + '": [{"id": ...}, ...]}')
    touched = []
    if 'user_request' in args:
        plan['user_request'] = args['user_request']; touched.append('user_request')
    for field, ids in (args.get('remove') or {}).items():
        if field not in LIST_FIELDS: raise ValueError('Cannot remove from ' + field)
        missing = set(ids) - {x.get('id') for x in plan.get(field, [])}
        if missing: raise ValueError('Unknown ' + field + ' id ' + ', '.join(sorted(missing)))
        plan[field] = [x for x in plan.get(field, []) if x.get('id') not in ids]
        touched += [field + ':' + i + ' removed' for i in ids]
    for field, items in (args.get('upsert') or {}).items():
        if field not in LIST_FIELDS: raise ValueError('Cannot upsert into ' + field)
        current = plan.setdefault(field, [])
        for item in items:
            if not isinstance(item, dict) or not item.get('id'): raise ValueError('Each ' + field + ' item needs an id')
            index = next((i for i, x in enumerate(current) if x.get('id') == item['id']), None)
            if index is None: current.append(item)
            else: current[index] = item
            touched.append(field + ':' + item['id'])
    targets = set(args.get('remove_relation_targets') or []) | {r.get('target') for r in args.get('set_relations') or []}
    if targets:
        plan['relations'] = [r for r in plan.get('relations', []) if r.get('target') not in targets] + list(args.get('set_relations') or [])
        touched += ['relations:' + t for t in sorted(targets)]
    if not touched: raise ValueError('patch_plan changed nothing')
    return plan, touched


def plan_changes(before, after):
    """Item ids that differ between two plan versions, for a focused re-review."""
    if before is None: return []
    changed = ['user_request'] if before.get('user_request') != after.get('user_request') else []
    for field in LIST_FIELDS:
        old = {x.get('id'): x for x in before.get(field, [])}; new = {x.get('id'): x for x in after.get(field, [])}
        changed += [field + ':' + str(i) for i in sorted(set(old) | set(new), key=str) if old.get(i) != new.get(i)]
    key = lambda r: json.dumps(r, sort_keys=True, ensure_ascii=False)
    old = {key(r) for r in before.get('relations', [])}; new = {key(r) for r in after.get('relations', [])}
    changed += sorted({'relations:' + json.loads(r).get('target', '') for r in old ^ new})
    return changed



def review_errors(report, previous):
    errors = []
    if not isinstance(report, dict):
        return ['Review must be an object']
    if report.get('verdict') not in ('pass', 'fail'):
        errors.append('Invalid verdict')
    issues = report.get('issues')
    closures = report.get('closures')
    if not isinstance(issues, list) or not isinstance(closures, list) or not isinstance(report.get('suggestions'), list):
        return errors + ['Missing issues, closures or suggestions array']
    ids = []
    for item in issues:
        if not isinstance(item, dict) or any(not isinstance(item.get(k), str) or not item[k].strip() for k in ('id','description','evidence')):
            errors.append('Issue requires id, description and evidence')
        else:
            ids.append(item['id'])
    if len(ids) != len(set(ids)):
        errors.append('Duplicate issue IDs')
    closed = {}
    for item in closures:
        if not isinstance(item, dict) or any(not isinstance(item.get(k), str) or not item[k].strip() for k in ('id','status','evidence')) or item.get('status') not in ('resolved','open'):
            errors.append('Invalid closure evidence')
            continue
        if item['id'] in closed:
            errors.append('Duplicate closure ID')
        closed[item['id']] = item
    for item in previous:
        closure = closed.get(item['id'])
        if closure is None:
            errors.append('Previous issue omitted ' + item['id'])
        elif closure['status'] == 'open' and item['id'] not in ids:
            errors.append('Open issue missing from issues ' + item['id'])
    if report.get('verdict') == 'pass' and (issues or any(x['status'] != 'resolved' for x in closed.values())):
        errors.append('Pass with unresolved issues')
    return errors


def run_plan(inputs, destination, config, max_tokens):
    root = Path(destination) / '03_plan'
    root.mkdir(parents=True, exist_ok=False)
    cfg = {**config, 'NATIVE_WEB_SEARCH': '0'}
    base = copy.deepcopy(inputs)
    max_turns = int(cfg.get('_POLICY', {}).get('plan_max_turns', 40))
    if max_turns < 1:
        raise ValueError('plan_max_turns must be positive')
    save(root/'input.json', base)
    catalog = artifacts(base.get('source_materials', []))
    public_catalog = [{k:v for k,v in item.items() if k not in ('path','text_path','excerpt')} for item in catalog.values()]
    save(root/'source_artifacts.json', public_catalog)
    policy = (ROOT/'prompts/03_plan.txt').read_text()
    policy += '''\n由你自主决定规划顺序，无03A到03E的强制子阶段。你可直接设计整个计划、局部更新、检查、请求独立审核。业务合理的重复信息、不同版本、重叠文件和有背景的冗余允许保留，不为去重删除有用的核对材料；冲突必须有可判断的来源、日期、生效规则或合理的未决处理。职业资料通常留在构造侧。只规划，不生成04真实文件。使用工具保存计划和提交。save_plan接受完整六块计划；修订优先用patch_plan按id增改删单个节点、载体、文件或成果要求，只传改动的条目，不要重发未改动的内容；upsert中的条目须是完整对象，set_relations会替换同一target的全部关系。update_plan按顶层字段整体替换，仅在需要重写整块时使用。check_plan检查结构。review_plan独立评审当前版本。submit_plan只接受当前版本结构通过且独立审核通过的计划。版本修改后原审核失效。不要输出长段计划到普通文本，使用工具。达到控制器轮数上限仍不通过则保留失败。'''
    policy += '\n任何影响数值、可核对性或需要猜测的歧义必须修复才能提交。纯风格建议可保留。对审核问题修订相关节点和构建规格，保持所有表述一致。修订后必须再次独立审核，确认旧问题关闭且没有新的实质问题。首轮审核给出完整问题清单，之后的审核只核对修复情况和改动带来的新矛盾，因此应一次改完同一轮的全部问题再送审。达到轮数上限仍未通过则以needs_repair停止，不能作为成功提交。'
    policy += '\n输入正文可能只是摘录。source_artifact_catalog列出已下载原文件。可调用read_source_text分段查看完整提取正文，无需一次读完整文档；必须注明实际查阅范围，不能声称看过未读取页面或图像。针对原文件已有内容设计审查、更新或比较任务，允许原文件自身的结论作为背景，只禁止直接提供当前任务的目标答案。逐个评估原文件的业务用途，适用时在reference_files指定reuse或adapt并填写source_ids。reuse保持原文件字节和格式，由构建器复制；adapt说明使用位置、改编范围和保留/损失内容。仅作意图线索的来源可留在构造侧，但需在审核时解释不进入任务的业务原因。不得因正文截断或文件较长自动改为合成。'
    policy += '\n真实交付物要尊重原格式。内容可以按任务需要改编、摘编或改写，但进入 inputs 的文件格式必须与原件一致：原件是 PDF 就用 PDF，是 DOCX 就用 DOCX，是 XLSX、PPTX、扫描件就保持对应格式，不得因为好做而压成 MD、TXT 或 CSV。原件适合直接使用时优先 reuse，按原字节和原格式进入 inputs；需要改写内容、或原文会泄漏目标答案时改为 adapt，同样保持与原件相同的格式，并说明保留和损失的内容、写清来源与哈希。非真实交付物的合成材料按业务需要选择格式，不强制复用无关文件，最后才合成缺少的输入。全文始终保存在本地，content只是预览。可用search_source_text按关键词定位完整提取正文中的字符范围，再用read_source_text读取上下文。允许只核验任务所需章节后复用完整文件，同时准确记录查阅范围。'
    save(root/'prompt.json', {'system':policy})
    def tool(name, desc, props, required):
        return {'type':'function','function':{'name':name,'description':desc,'parameters':{'type':'object','properties':props,'required':required,'additionalProperties':False}}}
    tools = [tool('save_plan','Save the complete planning artifact',{'plan':PLAN},['plan']),
             tool('update_plan','Replace selected top-level plan fields',{'changes':{'type':'object','properties':PLAN['properties'],'additionalProperties':False}},['changes'])]
    item_lists={k:PLAN['properties'][k] for k in LIST_FIELDS}
    id_lists={k:{'type':'array','items':{'type':'string'}} for k in LIST_FIELDS}
    tools.append(tool('patch_plan','Edit the saved plan by item id without resending unchanged items',{
        'user_request':{'type':'string'},
        'upsert':{'type':'object','properties':item_lists,'additionalProperties':False},
        'remove':{'type':'object','properties':id_lists,'additionalProperties':False},
        'set_relations':PLAN['properties']['relations'],
        'remove_relation_targets':{'type':'array','items':{'type':'string'}}},[]))
    tools += [tool(n,d,{},[]) for n,d in [('check_plan','Check current plan schema and references'),('review_plan','Request independent semantic review of current plan'),('submit_plan','Submit current approved plan')]]
    tools.append(tool('read_source_text','Read a range of full extracted source text',{'source_id':{'type':'string'},'start':{'type':'integer'},'length':{'type':'integer'}},['source_id','start','length']))
    tools.append(tool('search_source_text','Search full extracted text, including beyond preview; returns offsets',{'source_id':{'type':'string'},'query':{'type':'string'},'start':{'type':'integer'},'limit':{'type':'integer'}},['source_id','query','start','limit']))
    messages=[{'role':'system','content':policy},{'role':'user','content':json.dumps({**base,'source_artifact_catalog':public_catalog},ensure_ascii=False)}]
    plan=None; version=0; reviewed=None; total_calls=0; started=time.monotonic(); usages=[]; accepted=False
    pending=[]; review_count=0; last_reviewed=None
    seed=cfg.get('_PLAN_RESUME')
    if seed:
        # Continue the last saved version of an exhausted run instead of regenerating intent and plan.
        plan=copy.deepcopy(seed['plan']); version=1; pending=list(seed.get('pending_issues') or [])
        last_reviewed=copy.deepcopy(plan); review_count=1
        save(root/'plan_v01.json',plan); save(root/'resumed_from.json',{'source':seed.get('source'),'pending_issues':pending})
        messages.append({'role':'user','content':'上一次规划达到轮数上限。其最后一版方案已载入为当前版本1，不要重新save_plan整份计划。下面是当前方案和尚未关闭的审核问题。用patch_plan逐项修复全部问题后调用review_plan，通过后submit_plan。\n'+json.dumps({'current_plan':plan,'pending_issues':pending},ensure_ascii=False)})
    def api(msgs, functions=None, label='planner'):
        nonlocal total_calls
        total_calls+=1; idx=total_calls
        save(root/f'call_{idx:02d}_request.json',{'role':label,'model':cfg['OPENAI_MODEL'],'messages':msgs,'tools':functions})
        t=time.monotonic(); r=complete(cfg,msgs,max_tokens,functions)
        save(root/f'call_{idx:02d}_response.json',r); usages.append(r.get('usage',{}))
        print(json.dumps({'call':idx,'role':label,'elapsed':round(time.monotonic()-t,2)}),flush=True)
        return r['choices'][0]['message']
    def check():
        if plan is None: return ['No saved plan']
        errors = output_errors('03_plan',{'task_id':base['task_id'],'status':'ok','result':plan,'issues':[]},base)
        return errors if errors else binding_errors(plan,catalog)
    try:
        for turn in range(max_turns):
            msg=api(messages,tools); messages.append(msg)
            calls=msg.get('tool_calls',[])
            if not calls:
                messages.append({'role':'user','content':'请调用工具继续规划或提交。只有submit_plan通过才完成。'})
            for tc in calls:
                name=tc['function']['name']
                try:
                    args=json.loads(tc['function']['arguments'])
                    if not isinstance(args, dict):
                        raise ValueError('Tool arguments must be an object')
                    if name in ('save_plan','update_plan'):
                        if name=='save_plan':
                            if not isinstance(args.get('plan'), dict): raise ValueError('plan must be an object')
                            plan=copy.deepcopy(args['plan'])
                        else:
                            if plan is None: raise ValueError('Save a plan first')
                            if not isinstance(args.get('changes'), dict): raise ValueError('changes must be an object')
                            plan.update(copy.deepcopy(args['changes']))
                        version+=1; reviewed=None
                        save(root/f'plan_v{version:02d}.json',plan)
                        result={'version':version,'saved':True}
                    elif name=='patch_plan':
                        if plan is None: raise ValueError('Save a plan first')
                        plan,touched=apply_patch(plan,args)
                        version+=1; reviewed=None
                        save(root/f'plan_v{version:02d}.json',plan)
                        result={'version':version,'saved':True,'changed':touched}
                    elif name=='search_source_text':
                        result=search_source(catalog,**args)
                    elif name=='read_source_text':
                        result=read_source(catalog,**args)
                    elif name=='check_plan': result={'version':version,'errors':check()}
                    elif name=='review_plan':
                        errors=check()
                        if errors: result={'version':version,'errors':errors,'reviewed':False}
                        else:
                            reviewed=None
                            review_count+=1
                            scope=FIRST_ROUND if last_reviewed is None else LATER_ROUND.format(round=review_count)
                            audit=api([{'role':'system','content':REVIEW_PROMPT+'\n'+scope}, {'role':'user','content':json.dumps({'inputs':base,'plan':plan,'previous_issues':pending,'review_round':review_count,'changed_since_last_review':plan_changes(last_reviewed,plan),'source_artifact_catalog':public_catalog},ensure_ascii=False)}],label='independent_review')
                            result=json.loads(audit['content'])
                            errors=review_errors(result,pending)
                            save(root/f'review_{review_count:02d}_v{version:02d}.json',{'report':result,'validation_errors':errors})
                            reviewed=None
                            if not errors:
                                last_reviewed=copy.deepcopy(plan)
                                pending=result['issues']
                                if result['verdict']=='pass' and not pending:
                                    reviewed=version
                            result={'report':result,'validation_errors':errors,'submission_allowed':reviewed==version,'pending_issues':pending}
                    elif name=='submit_plan':
                        errors=check(); accepted=not errors and reviewed==version and not pending
                        result={'accepted':accepted,'errors':errors,'current_version_review_pass':reviewed==version}
                        if accepted: save(root/'final_plan.json',plan)
                    else: result={'error':'Unknown tool'}
                except (ValueError,KeyError,TypeError,AttributeError,IndexError) as exc:
                    result={'error':str(exc) or type(exc).__name__}
                messages.append({'role':'tool','tool_call_id':tc['id'],'content':json.dumps(result,ensure_ascii=False)})
                with (root/'events.jsonl').open('a') as f: f.write(json.dumps({'turn':turn+1,'tool':name,'version':version,'result':result},ensure_ascii=False)+'\n')
                print(json.dumps({'turn':turn+1,'tool':name,'version':version,'accepted':accepted}),flush=True)
                if accepted: break
            save(root/'messages.json',messages)
            if accepted: break
    except Exception as exc:
        save(root/'transport_error.json', {'error_type':type(exc).__name__, 'message':str(exc).replace(cfg.get('OPENAI_API_KEY','__NO_KEY__'),'[REDACTED]')})
        raise
    finally:
        usage = {
            'prompt_tokens':sum(u.get('prompt_tokens',0) for u in usages),
            'completion_tokens':sum(u.get('completion_tokens',0) for u in usages),
            'prompt_tokens_details':{'cached_tokens':sum(u.get('prompt_tokens_details',{}).get('cached_tokens',0) for u in usages)},
        }
        validation = {'stage':'03_plan', 'mode':'pure_agentic',
            'format_and_contract_pass':bool(accepted), 'status':'ok' if accepted else 'blocked',
            'errors':[] if accepted else ['Plan not accepted; inspect events and review evidence'],
            'elapsed_seconds':round(time.monotonic()-started,3), 'usage':usage,
            'model':cfg['OPENAI_MODEL'], 'calls':total_calls, 'versions':version,
            'pending_issues':pending}
        save(root/'validation.json',validation)
        if accepted:
            save(root/'parsed.json', {'task_id':base['task_id'],'status':'ok','result':plan,'issues':[]})
    return validation, plan if accepted else None
