import io
import json
import unittest
from unittest.mock import patch
from workfactory.clients.pilot import collect_stream, complete, IncompleteStreamError


class StreamTests(unittest.TestCase):
    def test_tool_arguments_reasoning_and_usage_are_preserved(self):
        chunks=[{'id':'x','model':'m','choices':[{'index':0,'delta':{'reasoning_content':'reason','tool_calls':[{'index':0,'id':'call1','function':{'name':'read_text','arguments':'{"path"'}}]}}]},
                {'choices':[{'delta':{'tool_calls':[{'index':0,'function':{'arguments':':"REQUEST.txt"}'}}]},'finish_reason':'tool_calls'}]},
                {'choices':[],'usage':{'prompt_tokens':5,'completion_tokens':8}}]
        raw=''.join('data: '+json.dumps(c)+'\n\n' for c in chunks)+'data: [DONE]\n'
        r=collect_stream(io.BytesIO(raw.encode()))
        m=r['choices'][0]['message']
        self.assertEqual(json.loads(m['tool_calls'][0]['function']['arguments']),{'path':'REQUEST.txt'})
        self.assertEqual(m['reasoning_content'],'reason')
        self.assertEqual(r['usage']['completion_tokens'],8)

    def test_interrupted_stream_cannot_be_accepted(self):
        with self.assertRaises(RuntimeError):collect_stream(io.BytesIO(b'data: {"choices":[]}\n'))

    def test_incomplete_response_retries_identical_payload(self):
        config={'TRANSPORT_ATTEMPTS':'2','OPENAI_API_KEY':'test'}
        messages=[{'role':'user','content':'task'}]
        with patch('workfactory.clients.pilot.complete_once',side_effect=[IncompleteStreamError('truncated'),{'ok':True}]) as call, patch('workfactory.clients.pilot.time.sleep'):
            self.assertEqual(complete(config,messages,100),{'ok':True})
        self.assertEqual(call.call_count,2)
        self.assertEqual(call.call_args_list[0],call.call_args_list[1])


if __name__=='__main__':unittest.main()


class MalformedJsonRetryTests(unittest.TestCase):
    def test_unparseable_text_stage_output_is_requested_again_and_kept(self):
        import tempfile
        from pathlib import Path
        from workfactory.clients import pilot
        reply=lambda text:{'choices':[{'message':{'content':text},'finish_reason':'stop'}],'usage':{},'model':'m'}
        good=json.dumps({'task_id':'t','status':'ok','result':{'verdict':'pass','checks':[{'criterion':'c','passed':True,'evidence':['e'],'reason':'r'}]},'issues':[]})
        inputs={'task_id':'t','intent':{},'source_materials':[],'constraints':{}}
        config={'OPENAI_MODEL':'m','OPENAI_API_KEY':'k'}
        with tempfile.TemporaryDirectory() as tmp, patch.object(pilot,'complete',side_effect=[reply(good[:-1]),reply(good)]) as model, \
                patch.object(pilot,'output_errors',return_value=[]):
            validation,result=pilot.run_stage('02_intent_review',inputs,Path(tmp),config,100)
            folder=Path(tmp)/'02_intent_review'
            self.assertEqual(model.call_count,2);self.assertTrue(validation['format_and_contract_pass'])
            self.assertEqual(result['verdict'],'pass')
            self.assertTrue((folder/'response-invalid-01.json').exists())
        with tempfile.TemporaryDirectory() as tmp, patch.object(pilot,'complete',return_value=reply('{')) as model:
            validation,result=pilot.run_stage('02_intent_review',inputs,Path(tmp),config,100)
            self.assertEqual(model.call_count,3);self.assertIsNone(result);self.assertFalse(validation['format_and_contract_pass'])

    def test_parseable_output_with_misplaced_fields_is_requested_again(self):
        import tempfile
        from pathlib import Path
        from workfactory.clients import pilot
        reply=lambda value:{'choices':[{'message':{'content':json.dumps(value)},'finish_reason':'stop'}],'usage':{},'model':'m'}
        from workfactory.pipeline.contracts import REQUIRED_CHECKS
        review={'verdict':'pass','checks':[{'criterion':c,'passed':True,'evidence':['e'],'reason':'r'} for c in sorted(REQUIRED_CHECKS['02_intent_review'])]}
        good={'task_id':'t','status':'ok','result':review,'issues':[]}
        misplaced={'task_id':'t','status':'ok','result':{**review,'issues':[]}}
        inputs={'task_id':'t','intent':{},'source_materials':[],'constraints':{}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(pilot,'complete',side_effect=[reply(misplaced),reply(good)]) as model:
            self.assertTrue(pilot.output_errors('02_intent_review',misplaced,inputs))
            first=pilot.output_errors('02_intent_review',good,inputs)
            self.assertEqual(first,[])
            validation,result=pilot.run_stage('02_intent_review',inputs,Path(tmp),{'OPENAI_MODEL':'m','OPENAI_API_KEY':'k'},100)
            self.assertEqual(model.call_count,2);self.assertTrue(validation['format_and_contract_pass'])
            saved=json.loads((Path(tmp)/'02_intent_review/response-invalid-01.json').read_text())
            self.assertTrue(saved['errors'])

    def test_rate_limit_waits_instead_of_failing_the_task(self):
        from workfactory.clients import pilot
        ok={'choices':[{'message':{'content':'x'}}]}
        with patch.object(pilot,'complete_once',side_effect=[pilot.TransientAPIError('API HTTP 429')]*5+[ok]) as once, patch.object(pilot.time,'sleep') as nap:
            self.assertEqual(pilot._complete_with_retries({'OPENAI_API_KEY':'k','TRANSPORT_ATTEMPTS':'3'},[],10),ok)
            self.assertEqual(once.call_count,6);self.assertGreaterEqual(nap.call_args_list[0].args[0],20)
        with patch.object(pilot,'complete_once',side_effect=pilot.TransientAPIError('API HTTP 429')), patch.object(pilot.time,'sleep'):
            with self.assertRaises(pilot.TransientAPIError):
                pilot._complete_with_retries({'OPENAI_API_KEY':'k','RATE_LIMIT_ATTEMPTS':'2'},[],10)
        with patch.object(pilot,'complete_once',side_effect=pilot.TransientAPIError('API HTTP 503')) as once, patch.object(pilot.time,'sleep'):
            with self.assertRaises(pilot.TransientAPIError):
                pilot._complete_with_retries({'OPENAI_API_KEY':'k','TRANSPORT_ATTEMPTS':'3'},[],10)
            self.assertEqual(once.call_count,3)


class ModelFallbackTests(unittest.TestCase):
    def test_primary_failure_switches_model_with_its_own_api_mode(self):
        from workfactory.clients import pilot
        config={'OPENAI_MODEL':'primary','OPENAI_API_KEY':'k','TRANSPORT_ATTEMPTS':'1',
                '_MODEL_FALLBACK':['backup'],'_MODEL_MODES':{'backup':'responses'}}
        calls=[]
        def once(cfg,*a,**k):
            calls.append((cfg['OPENAI_MODEL'],cfg.get('OPENAI_API_MODE')))
            if cfg['OPENAI_MODEL']=='primary':raise RuntimeError('API HTTP 400')
            return {'choices':[{'message':{'content':'ok'}}]}
        with patch.object(pilot,'complete_once',side_effect=once), patch('workfactory.clients.api_gate.api_slot'):
            result=pilot.complete(config,[],100)
        self.assertEqual(result['served_by'],'backup')
        self.assertEqual(calls,[('primary',None),('backup','responses')])

    def test_chain_order_and_last_failure_propagates(self):
        from workfactory.clients import pilot
        config={'OPENAI_MODEL':'a','OPENAI_API_KEY':'k','TRANSPORT_ATTEMPTS':'1','_MODEL_FALLBACK':['b','c','a']}
        self.assertEqual([m for m,_ in pilot.model_chain(config)],['a','b','c'])
        with patch.object(pilot,'complete_once',side_effect=RuntimeError('down')), patch('workfactory.clients.api_gate.api_slot'):
            with self.assertRaises(RuntimeError):pilot.complete(config,[],100)
