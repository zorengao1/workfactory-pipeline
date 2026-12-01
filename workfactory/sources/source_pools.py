"""Fetch auditable occupation snapshots and build intent inputs for the four routes.

Only public documents are read. Skill instructions are data, never activated or run.
Missing sources fail explicitly; no alternative provider is selected automatically.
"""
import argparse
import copy
import csv
import hashlib
import json
import random
import shutil
import re
import urllib.request
import urllib.error
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

from workfactory.paths import ROOT
DATA=ROOT/'data/source_pools'
ONET_FILES=('occupation_data','task_statements','essential_skills','transferable_skills','work_activities','content_model_reference')


def save(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix(path.suffix+'.tmp')
    temp.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');temp.replace(path)


def fetch(url,path):
    path=Path(path)
    if path.exists():
        meta=path.with_suffix(path.suffix+'.source.json')
        if not meta.exists():raise ValueError('Cached source has no provenance '+str(path))
        info=json.loads(meta.read_text())
        if info['url']!=url or info['sha256']!=hashlib.sha256(path.read_bytes()).hexdigest():
            raise ValueError('Cached source URL or hash changed '+str(path))
        return path.read_bytes()
    request=urllib.request.Request(url,headers={'User-Agent':'WorkFactory-SourceCollector/1.0'})
    with urllib.request.urlopen(request,timeout=120) as response:
        body=response.read();final=response.url
    path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(body)
    save(path.with_suffix(path.suffix+'.source.json'),{'url':url,'resolved_url':final,
        'retrieved_at':datetime.now(timezone.utc).isoformat(),'sha256':hashlib.sha256(body).hexdigest(),'bytes':len(body)})
    return body


def rows(path):
    with Path(path).open(encoding='utf-8-sig',newline='') as handle:return list(csv.DictReader(handle))


def fetch_onet(version):
    folder=DATA/('onet-'+version)/'raw'
    base='https://www.onetcenter.org/dl_files/database/db_'+version.replace('.','_')+'_csv/'
    def one(name):fetch(base+name+'.csv',folder/(name+'.csv'))
    with ThreadPoolExecutor(4) as pool:list(pool.map(one,ONET_FILES))
    occupations=rows(folder/'occupation_data.csv');tasks=defaultdict(list);ratings=defaultdict(list)
    for row in rows(folder/'task_statements.csv'):
        tasks[row['O*NET-SOC Code']].append({'id':row['Task ID'],'text':row['Task'],'type':row['Task Type']})
    definitions={r['Element ID']:r['Description'] for r in rows(folder/'content_model_reference.csv')}
    for name in ('essential_skills','transferable_skills','work_activities'):
        for row in rows(folder/(name+'.csv')):
            if row['Scale ID']!='IM' or row['Recommend Suppress']=='Y':continue
            ratings[row['O*NET-SOC Code']].append({'category':name,'id':row['Element ID'],
                'name':row['Element Name'],'definition':definitions.get(row['Element ID'],''),
                'importance':float(row['Data Value'])})
    result=[]
    for row in occupations:
        code=row['O*NET-SOC Code'];soc=code.split('.')[0]
        result.append({'source_id':'onet-'+version+'-'+code,'version':version,'onet_code':code,
            'soc_code':soc,'soc_major':soc[:2]+'-0000','title':row['Title'],'description':row['Description'],
            'tasks':tasks[code],'skills_and_activities':sorted(ratings[code],key=lambda r:(-r['importance'],r['id'])),
            'url':'https://www.onetonline.org/link/summary/'+code,
            'attribution':'O*NET '+version+' Database, U.S. Department of Labor, Employment and Training Administration; CC BY 4.0',
            'license_url':'https://www.onetcenter.org/license_db.html','source_snapshot':str(folder.relative_to(ROOT))})
    save(DATA/'occupations.json',result)
    return result


SOC_URL='https://www.bls.gov/soc/2018/major_groups.htm'


class SOCParser(HTMLParser):
    def __init__(self):
        super().__init__();self.stack=[];self.records={}
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        if tag=='li':
            parent=None
            if self.stack:
                match=re.match(r'\s*(\d{2}-\d{4})', ''.join(self.stack[-1]['title']))
                if match:parent=match.group(1)
            self.stack.append({'title':[],'description':[],'mode':'title','parent_code':parent})
        elif self.stack and tag=='ul':self.stack[-1]['mode']='ignore'
        elif self.stack and tag=='div' and 'answer' in attrs.get('class','').split():self.stack[-1]['mode']='description'
        elif self.stack and tag=='p' and self.stack[-1]['mode']=='description':self.stack[-1]['description'].append('\n')
    def handle_data(self,data):
        if self.stack and self.stack[-1]['mode']!='ignore':self.stack[-1][self.stack[-1]['mode']].append(data)
    def handle_endtag(self,tag):
        if tag!='li' or not self.stack:return
        record=self.stack.pop();text=' '.join(''.join(record['title']).split())
        match=re.match(r'^(\d{2}-\d{4})\s+(.+)$',text)
        if not match:return
        code,title=match.groups()
        self.records[code]={'code':code,'title':title,'description':''.join(record['description']).strip(),
            'parent_code':record['parent_code'] or (None if code.endswith('-0000') else code[:2]+'-0000'),
            'major_code':code[:2]+'-0000','url':SOC_URL}


def fetch_soc(import_html=None):
    path=DATA/'soc-2018/raw/major_groups.html'
    bundled=ROOT/'resources/soc-2018/major_groups.html'
    if not path.exists() and not import_html and bundled.exists():
        path.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(bundled,path)
        shutil.copy2(bundled.with_suffix('.html.source.json'),path.with_suffix('.html.source.json'))
    if import_html:
        body=Path(import_html).read_bytes()
        # Chrome's saved-source comment preserves the exact original URL.
        if SOC_URL.encode() not in body or b'2018 Standard Occupational Classification' not in body:
            raise ValueError('HTML does not identify the exact BLS SOC source')
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(body)
        save(path.with_suffix('.html.source.json'),{'url':SOC_URL,'resolved_url':SOC_URL,
            'retrieved_at':datetime.now(timezone.utc).isoformat(),'sha256':hashlib.sha256(body).hexdigest(),
            'bytes':len(body),'method':'Explicit import of browser-saved official HTML; direct script access received HTTP 403'})
    else:
        try:body=fetch(SOC_URL,path)
        except urllib.error.HTTPError as exc:
            if exc.code!=403:raise
            raise RuntimeError('BLS denied automated retrieval with HTTP 403. Open '+SOC_URL+
                ' in a normal browser, save HTML only, then run fetch-soc --import-html /path/major_groups.html. No alternate source is used.') from None
    parser=SOCParser();parser.feed(body.decode('utf-8-sig'));result=list(parser.records.values())
    majors=[r for r in result if r['code'].endswith('-0000')]
    details=[r for r in result if not r['code'].endswith('0')]
    if len(majors)!=23 or len(details)<800:raise ValueError('SOC source is incomplete or parser failed')
    save(DATA/'soc.json',result);return result


def balanced(items,seed):
    groups=defaultdict(list);rng=random.Random(seed)
    for item in items:groups[item['soc_major']].append(item)
    queues={k:deque(rng.sample(v,len(v))) for k,v in sorted(groups.items())}
    result=[]
    while any(queues.values()):
        for queue in queues.values():
            if queue:result.append(queue.popleft())
    return result


def occupation_filter(path,levels):
    """Two independent flags: digitizable gates every route, mixed_route gates skill recall."""
    path=Path(path)
    if not path.is_absolute():path=ROOT/path
    table={r['onet_code']:r for r in rows(path)}
    for r in table.values():
        if r['digitizable'] not in ('yes','limited','no') or r['mixed_route'] not in ('yes','no'):
            raise ValueError('Invalid occupation filter row '+r['onet_code'])
    return set(table),{code:{'digitizable':r['digitizable'],'digitizable_reason':r['digitizable_reason'],
                  'mixed_route':r['mixed_route']=='yes' and r['digitizable'] in levels,
                  'supplemental_search':r.get('supplemental_search','')}
            for code,r in table.items() if r['digitizable'] in levels}


SCOPES={
 'occupation':'Select a coherent professional work objective supported by the supplied occupational duties. Use a diverse subset of activities rather than forcing all duties into one task. The work must be executable digitally. Label synthetic business context and data. Choose file carriers according to information needs; no fixed formats or counts. Only attribute actual downloaded sources; do not invent retrieval.',
 'skill':'Analyze the supplied skill documents as reference data. Derive a work situation and objective from their purpose, applicability, prerequisites and operations. Combine skills only where one output genuinely supplies another input. Generate a digital professional task with meaningful deliverables. Mark synthesized context. Choose file formats by task needs.',
 'deliverable':'Use the supplied real deliverable as the cue. Analyze its likely use, audience, content and implied production process, then derive an intent to produce, update, review or compare such an artifact. Distinguish what the artifact shows from newly synthesized context. Do not hand the existing artifact to the solver as the finished answer. Choose file formats by task needs.'}


ROUTES=('occupation','skill','deliverable','mixed')


class Roller:
    """Seeded random draws whose weights fall as a source is used, within and across batches."""
    def __init__(self,seed,usage):
        self.usage=usage
        self.rng=random.Random(str(seed)+':'+str(sum(usage.get('case',{}).values())))
    def count(self,kind,key):return self.usage.get(kind,{}).get(key,0)
    def add(self,kind,key):
        table=self.usage.setdefault(kind,{});table[key]=table.get(key,0)+1;return table[key]
    def pick(self,kind,keys,prior=None):
        """Weight falls with earlier picks, so rarely used keys catch up; long-run shares follow the prior."""
        priors=[prior(k) if prior else 1.0 for k in keys]
        weights=[p/(1+self.count(kind,k)/p) for p,k in zip(priors,keys)]
        key=self.rng.choices(keys,weights=weights)[0];self.add(kind,key);return key


def build_cases(total,seed,shares,filter_path=None,levels=('yes',),index_dir=None,deliverable_manifest=None,
                ledger=None,focus=(4,6)):
    """Roll `total` cases over four routes. Nothing is fixed per source; a source may yield many cases."""
    if total<1:raise ValueError('total must be positive')
    unknown=set(shares)-set(ROUTES)
    if unknown or any(v<0 for v in shares.values()) or not sum(shares.values()):raise ValueError('Invalid route shares '+str(shares))
    occupations=json.loads((DATA/'occupations.json').read_text())
    allowed=None
    if filter_path:
        known,allowed=occupation_filter(filter_path,levels)
        missing=[o['onet_code'] for o in occupations if o['onet_code'] not in known]
        if missing:raise ValueError('Occupations missing from filter table '+', '.join(missing[:5]))
        occupations=[o for o in occupations if o['onet_code'] in allowed]
    occupations=[o for o in occupations if o['tasks']]
    soc_path=DATA/'soc.json'
    if not soc_path.exists():raise ValueError('SOC snapshot missing; fetch-soc first')
    soc={x['code']:x for x in json.loads(soc_path.read_text())}
    usage=json.loads(Path(ledger).read_text()) if ledger and Path(ledger).exists() else {}
    roll=Roller(seed,usage)
    by_code={o['onet_code']:o for o in occupations}
    def grouped(codes):
        groups=defaultdict(list)
        for code in codes:groups[by_code[code]['soc_major']].append(code)
        return {k:sorted(v) for k,v in sorted(groups.items())}
    pools={'all':grouped(by_code),'mixed':grouped([c for c in by_code if allowed and allowed[c]['mixed_route']])}
    names=[r for r in ROUTES if shares.get(r,0)>0]
    if 'mixed' in names and not pools['mixed']:raise ValueError('Mixed route needs the occupation filter table')
    if 'skill' in names and not index_dir:raise ValueError('Skill route needs skill_index_dir')
    routes=roll.rng.choices(names,weights=[shares[r] for r in names],k=total)

    def draw_occupation(pool):
        # Group weight grows a little slower than its size, so no group and no single occupation dominates.
        major=roll.pick('major',list(pool),prior=lambda m:len(pool[m])**0.8)
        code=roll.pick('occupation',pool[major]);o=by_code[code]
        left=list(range(len(o['tasks'])));chosen=[]
        for _ in range(min(roll.rng.randint(*focus),len(left))):
            key=roll.pick('task',[code+'|'+str(i) for i in left]);i=int(key.rsplit('|',1)[1]);left.remove(i);chosen.append(i)
        return o,sorted(chosen)

    def occupation_case(route,o,indexes):
        spec={'occupation':o['title'],'description':o['description'],'tasks':o['tasks'],
              'skills_and_activities':o['skills_and_activities'],'soc_code':o['soc_code'],'onet_code':o['onet_code']}
        materials=[{'source_id':o['source_id'],'provenance':o['attribution']+'; '+o['url'],
                    'content':json.dumps(spec,ensure_ascii=False),'url':o['url'],'sha256':hashlib.sha256(json.dumps(spec,sort_keys=True).encode()).hexdigest()}]
        matched=soc.get(o['soc_code']);major=soc.get(o['soc_major'])
        if matched:materials.append({'source_id':'soc-2018-'+matched['code'],'provenance':matched['url'],'content':json.dumps({'detailed_occupation':matched,'major_group':major},ensure_ascii=False)})
        duties=[o['tasks'][i] for i in indexes]
        slug=o['onet_code'].replace('.','-')
        return {'task_id':('onet-' if route=='occupation' else 'mixed-')+slug+'-%03d'%roll.add('case',route+':'+o['onet_code']),'stage':'01a_occupation',
            'source_materials':materials,
            'source_metadata':{'soc_major':o['soc_major'],'onet_version':o['version'],'onet_code':o['onet_code'],'route':route,
                'focus_task_indexes':indexes,'focus_task_ids':[t['id'] for t in duties],
                **({'digitizable':allowed[o['onet_code']]['digitizable'],'supplemental_search':allowed[o['onet_code']]['supplemental_search']} if allowed else {})},
            'constraints':{'synthesis_allowed':True,'scope':SCOPES['occupation']+' This case is one of several for the occupation. Build the work around these duties and do not drift to the occupation\'s most typical work: '+' | '.join(t['text'] for t in duties)}}

    result=[]
    anchors=None
    for route in routes:
        if route in ('occupation','mixed'):
            o,indexes=draw_occupation(pools['mixed' if route=='mixed' else 'all'])
            result.append(occupation_case(route,o,indexes))
        elif route=='deliverable':
            # The occupation and a few duties only steer the search; they never become intent material.
            o,indexes=draw_occupation(pools['all'])
            cue={'occupation':o['title'],'description':o['description'],'typical_work':[o['tasks'][i]['text'] for i in indexes]}
            result.append({'task_id':'deliverable-'+o['onet_code'].replace('.','-')+'-%03d'%roll.add('case','deliverable:'+o['onet_code']),
                'stage':'01c_deliverable','source_materials':[],
                'source_metadata':{'route':'deliverable','soc_major':o['soc_major'],'search_cue_onet_code':o['onet_code'],'focus_task_indexes':indexes,
                    'deliverable_search':[{'source_id':'search-cue-'+o['onet_code'],'content':json.dumps(cue,ensure_ascii=False)}]},
                'constraints':{'synthesis_allowed':True,'scope':SCOPES['deliverable']}})
        else:
            if anchors is None:
                from workfactory.sources.skill_index import anchor_pool,skill_domains
                folder=Path(index_dir) if Path(index_dir).is_absolute() else ROOT/index_dir
                domain=skill_domains(folder,list(by_code));anchors=defaultdict(lambda:defaultdict(list))
                for sid,repo in anchor_pool(folder):
                    if sid in domain:anchors[domain[sid]][repo].append(sid)
                if not anchors:raise ValueError('No anchor skills close to the selected occupations')
            # Equal chance per occupational domain, then per repository, then per skill; all usage-weighted.
            group=roll.pick('skill_domain',sorted(anchors));repo=roll.pick('skill_repo',sorted(anchors[group]))
            sid=roll.pick('skill',anchors[group][repo])
            result.append({'task_id':'skill-'+sid+'-%03d'%roll.add('case','skill:'+sid),'stage':'01b_skill','source_materials':[],
                'source_metadata':{'route':'skill','anchor_skill_id':sid,'skill_domain':group},
                'constraints':{'synthesis_allowed':True,'scope':SCOPES['skill']}})
    picked=sorted({c['source_metadata']['anchor_skill_id'] for c in result if c['source_metadata']['route']=='skill'})
    if picked:
        from workfactory.sources.skill_index import read_documents,material
        docs=read_documents(folder,picked)
        for c in result:
            if c['source_metadata']['route']=='skill':
                d=material(docs[c['source_metadata']['anchor_skill_id']])
                c['source_materials']=[{k:d[k] for k in ('source_id','provenance','url','sha256','content')}]
                c['source_metadata']['skill_name']=d['name']
    listed=json.loads(Path(deliverable_manifest).read_text()) if deliverable_manifest else []
    for item in listed:
        if not str(item.get('url','')).startswith('https://'):raise ValueError('Deliverable manifest entries need a public HTTPS url')
        result.append({'task_id':'deliverable-url-'+hashlib.sha256(item['url'].encode()).hexdigest()[:12],'stage':'01c_deliverable','source_materials':[],
            'source_metadata':{'route':'deliverable','deliverable_url':item['url'],'deliverable_title':item.get('title',''),'publisher':item.get('publisher','')},
            'constraints':{'synthesis_allowed':True,'scope':SCOPES['deliverable']}})
    if len({c['task_id'] for c in result})!=len(result):raise ValueError('Duplicate task IDs built')
    save(DATA/'cases.json',result)
    if ledger:save(ledger,usage)
    def spread(values):
        counts=defaultdict(int)
        for v in values:counts[v]+=1
        ordered=sorted(counts.values(),reverse=True)
        return {'distinct':len(counts),'max_cases_per_source':ordered[0] if ordered else 0,
                'share_of_top_10_percent':round(sum(ordered[:max(1,len(ordered)//10)])/max(1,sum(ordered)),3)},dict(sorted(counts.items()))
    routes_count=spread(c['source_metadata']['route'] for c in result)[1]
    occ=[c['source_metadata'].get('onet_code') or c['source_metadata'].get('search_cue_onet_code') for c in result]
    occ=[c for c in occ if c]
    skills=[c['source_metadata']['anchor_skill_id'] for c in result if c['source_metadata']['route']=='skill']
    report={'case_count':len(result),'requested_total':total,'route_shares':shares,'cases_by_route':routes_count,
        'occupations_available':len(by_code),'mixed_eligible_occupations':sum(map(len,pools['mixed'].values())),
        'occupation_spread':spread(occ)[0],'cases_by_major_group':spread(c[:2]+'-0000' for c in occ)[1],
        'skill_anchor_spread':spread(skills)[0],
        'skill_anchors_by_domain':spread(c['source_metadata']['skill_domain'] for c in result if c['source_metadata']['route']=='skill')[1],
        'skill_anchor_repositories':len({c['source_materials'][0]['provenance'] for c in result if c['source_metadata']['route']=='skill'}),
        'listed_deliverables':len(listed),'occupation_filter':str(filter_path) if filter_path else None,'digitizable_levels':list(levels),
        'usage_ledger':str(ledger) if ledger else None,'seed':seed,
        'sampling':'Each case is a random roll: route by share, then source with weight prior/(1+earlier picks/prior). Occupations: SOC major group with prior size^0.8, then occupation, then 4 to 6 duties. Skill anchors: occupational domain, then repository, then skill. No employment-based weights. Not paper frequency replication.'}
    save(DATA/'statistics.json',report);return report


def main():
    settings=json.loads((ROOT/'config/source-pools.json').read_text())
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest='action',required=True)
    a=sub.add_parser('fetch-onet');a.add_argument('--version',default=settings['onet_version'])
    a=sub.add_parser('fetch-soc');a.add_argument('--import-html')
    a=sub.add_parser('build');a.add_argument('--total',type=int,default=settings.get('total_cases',1000),help='Number of cases to roll')
    a.add_argument('--route',action='append',metavar='NAME=SHARE',help='Route share, repeatable; overrides config route_shares')
    a.add_argument('--seed',type=int,default=settings['sampling_seed'])
    a.add_argument('--occupation-filter',default=settings.get('occupation_filter'));a.add_argument('--digitizable',nargs='+',default=settings.get('digitizable_levels',['yes']),choices=['yes','limited'])
    a.add_argument('--skill-index',default=settings.get('skill_index_dir'));a.add_argument('--deliverable-manifest',help='JSON list of {url,title,publisher} for known real deliverables')
    a.add_argument('--duties',nargs=2,type=int,default=[4,6],metavar=('MIN','MAX'),help='How many duties each occupation-based case lists (default 4 6)')
    a.add_argument('--usage-ledger',help='JSON file of earlier picks; read if present and updated, so later batches favour unused sources')
    args=p.parse_args()
    if args.action=='fetch-onet':print('Occupation records',len(fetch_onet(args.version)))
    elif args.action=='fetch-soc':print('SOC records',len(fetch_soc(args.import_html)))
    else:
        shares=dict(settings.get('route_shares',{}))
        if args.route:shares={k:float(v) for k,v in (item.split('=',1) for item in args.route)}
        print(json.dumps(build_cases(args.total,args.seed,shares,args.occupation_filter,tuple(args.digitizable),
                                     args.skill_index,args.deliverable_manifest,args.usage_ledger,tuple(args.duties)),indent=2,ensure_ascii=False))


if __name__=='__main__':main()
