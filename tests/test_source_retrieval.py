import json
import unittest
from workfactory.sources.source_retrieval import source_urls, parse_research
from workfactory.clients.responses_adapter import request_payload

class MixedInputTests(unittest.TestCase):
    def test_native_search_has_required_tool_and_auditable_sources(self):
        p=request_payload({'OPENAI_MODEL':'gpt','NATIVE_WEB_SEARCH':'1'},[{'role':'user','content':'find'}],7000,None)
        self.assertEqual(p['tool_choice'],'required')
        self.assertIn('web_search_call.action.sources',p['include'])
        self.assertEqual(p['tools'][0]['type'],'web_search')
        self.assertFalse(p['stream'])
        self.assertEqual(source_urls({'output':[{'type':'web_search_call','action':{'sources':[{'url':'https://example.org/report'}]}}]}),['https://example.org/report'])
    def test_missing_real_artifact_rejected(self):
        with self.assertRaises(ValueError):parse_research('{}')
    def test_retrieval_model_overrides_main_model_and_forces_responses(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from workfactory.sources import source_retrieval
        seen=[]
        def model(config,messages,max_tokens):
            seen.append(config)
            return {'choices':[{'message':{'content':json.dumps({'professional_context':'c https://example.org','deliverable_title':'t',
                'deliverable_url':'https://example.org/r.pdf','publisher':'p','why_relevant':'w'})}}],
                'responses_raw':{'output':[{'type':'web_search_call','action':{'sources':[{'url':'https://example.org/r.pdf'}]}}]}}
        def download(url,folder,image):return {'url':url,'sha256':'ab'*32},'body'
        config={'OPENAI_MODEL':'deepseek-v4.1-flash-1017','OPENAI_API_KEY':'k',
                '_POLICY':{'sandbox':{'image':'img'},'retrieval':{'backend':'responses_web_search','model':'gpt-6.1-sol'}}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(source_retrieval,'complete',side_effect=model), \
                patch.object(source_retrieval,'download_deliverable',side_effect=download):
            source_retrieval.find_deliverable([{'content':'x'}],Path(tmp),config)
        self.assertEqual(seen[0]['OPENAI_MODEL'],'gpt-6.1-sol')
        self.assertEqual(seen[0]['OPENAI_API_MODE'],'responses')
        self.assertEqual(seen[0]['NATIVE_WEB_SEARCH'],'1')
        self.assertNotIn('OPENAI_API_MODE',config)
        config['_POLICY']['retrieval'].pop('model')
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            source_retrieval.find_deliverable([{'content':'x'}],Path(tmp),config)
