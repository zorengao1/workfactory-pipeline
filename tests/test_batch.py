import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from workfactory.pipeline.batch_generate import cases, run_case, StageRejected, text_stage, agent
from workfactory.clients.pilot import read_json, save


def example_cases():
    from workfactory.pipeline.pipeline_config import load_policy
    policy=load_policy();policy['source_cases']='config/cases.json'
    return cases(policy)


class BatchTests(unittest.TestCase):
    def test_resume_reuses_accepted_text_retry(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);path=root/'03_plan-retry-01/03_plan';path.mkdir(parents=True)
            save(path/'validation.json',{'format_and_contract_pass':True,'status':'ok'})
            save(path/'parsed.json',{'result':{'fixture':'saved plan'}})
            with patch('workfactory.pipeline.batch_generate.run_stage') as run:
                self.assertEqual(text_stage('03_plan',{},root,{}),{'fixture':'saved plan'})
            run.assert_not_called()

    def test_transport_resume_preserves_original_request_and_history(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);stage=root/'06_probe';stage.mkdir()
            history=[{'role':'user','content':'original visible task'}]
            save(stage/'05-request.json',{'messages':history})
            with patch('workfactory.pipeline.batch_generate.run_agent',return_value={'status':'ok','result':{}}) as run:
                agent('06_probe',{},root,stage,{},('outputs',))
            self.assertEqual(run.call_args.kwargs['resume_messages'],history)
            self.assertEqual(run.call_args.args[3],root/'06_probe-resume-01')
            self.assertTrue((stage/'05-request.json').exists())

    def test_matched_seeds_have_unique_ids_and_supported_resources(self):
        seeds=example_cases()
        self.assertEqual(len({c['task_id'] for c in seeds}),5)
        for c in seeds:
            self.assertEqual(c['constraints']['allowed_reference_formats'],[])
            self.assertNotIn('reference_file_count',c['constraints'])
            self.assertFalse(c['constraints']['external_retrieval'])

    def test_success_is_not_repeated_and_failed_attempt_is_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);case=example_cases()[0];config={'OPENAI_MODEL':'test','OPENAI_API_KEY':'secret'}
            with patch('workfactory.pipeline.batch_generate.attempt',side_effect=[StageRejected('bad plan'),'candidate.json']) as stage:
                run_case(case,root,config)
                run_case(case,root,config)
            self.assertEqual(stage.call_count,2)
            task=root/case['task_id']
            self.assertEqual(read_json(task/'attempt-01/status.json')['state'],'rejected')
            self.assertEqual(read_json(task/'status.json')['state'],'candidate_complete')

    def test_transport_failure_stops_case_and_redacts_secret(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);case=example_cases()[0];config={'OPENAI_MODEL':'test','OPENAI_API_KEY':'secret'}
            with patch('workfactory.pipeline.batch_generate.attempt',side_effect=RuntimeError('secret HTTP 429')) as stage:
                with self.assertRaises(RuntimeError):run_case(case,root,config)
            self.assertEqual(stage.call_count,1)
            text=(root/case['task_id']/'status.json').read_text()
            self.assertNotIn('secret',text)
            self.assertEqual(read_json(root/case['task_id']/'status.json')['state'],'error')


if __name__=='__main__':unittest.main()


class TaskScaleTests(unittest.TestCase):
    def test_scale_limit_reaches_every_case_only_when_configured(self):
        import json, tempfile
        from pathlib import Path
        from workfactory.pipeline.pipeline_config import source_cases
        with tempfile.TemporaryDirectory() as tmp:
            seeds=Path(tmp)/'c.json'
            seeds.write_text(json.dumps([{'task_id':'a','stage':'01a_occupation','source_materials':[{'content':'x'}],'constraints':{}}]))
            base={'source_cases':str(seeds),'allowed_reference_formats':[],'required_deliverable_formats':[]}
            self.assertNotIn('task_scale',source_cases(base)[0]['constraints'])
            text=source_cases({**base,'task_scale':{'max_deliverables':3,'max_reference_files':8}})[0]['constraints']['task_scale']
            self.assertIn('3',text);self.assertIn('8',text)


class SegmentTests(unittest.TestCase):
    def setUp(self):
        import workfactory.pipeline.batch_generate as bg
        bg.attempt  # noqa: B018  keeps the module attribute referenced for patching
    def test_segments_stop_where_they_should_and_gate_teacher_on_a_clean_probe(self):
        from workfactory.pipeline import batch_generate
        from workfactory.pipeline.batch_generate import run_case, StageRejected
        import tempfile
        case={'task_id':'t','stage':'01a_occupation','source_materials':[],'constraints':{}}
        plan={'user_request':'r','nodes':[],'carriers':[],'relations':[],'reference_files':[],'deliverable_requirements':[]}
        with tempfile.TemporaryDirectory() as tmp,patch.object(batch_generate,'attempt',return_value={'result':{'completion':'complete','findings':[]}}), \
                patch.object(batch_generate,'read_json',wraps=batch_generate.read_json):
            (Path(tmp)/'a').mkdir(exist_ok=True);run_case(case,Path(tmp)/'a',{'OPENAI_MODEL':'m','OPENAI_API_KEY':'k','_POLICY':{}},1,'all')
            self.assertEqual(json.loads((Path(tmp)/'a'/'t'/'status.json').read_text())['state'],'candidate_complete')
        with tempfile.TemporaryDirectory() as tmp,patch.object(batch_generate,'attempt',return_value=object()):
            run_case(case,Path(tmp)/'b',{'OPENAI_MODEL':'m','OPENAI_API_KEY':'k','_POLICY':{}},1,'environment')
            self.assertEqual(json.loads((Path(tmp)/'b'/'t'/'status.json').read_text())['state'],'environment_ready')
            run_case(case,Path(tmp)/'b',{'OPENAI_MODEL':'m','OPENAI_API_KEY':'k','_POLICY':{}},1,'environment')
            self.assertEqual(batch_generate.attempt.call_count,1)  # a finished segment is not repeated
        with tempfile.TemporaryDirectory() as tmp:
            dest=Path(tmp)/'c'/'t';dest.mkdir(parents=True)
            (dest/'status.json').write_text(json.dumps({'environment_ready':True,'environment_path':tmp,'plan_path':str(dest/'plan.json'),'environment_clean':False}))
            (dest/'plan.json').write_text(json.dumps(plan))
            with self.assertRaises(StageRejected):
                batch_generate.teacher_segment(case,Path(tmp),plan,dest,{'OPENAI_MODEL':'m','_POLICY':{'require_clean_environment':True}})
