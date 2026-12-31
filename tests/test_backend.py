import unittest
import httpx
from core import OpenAIBackend,KernelRuntime

class BackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_instance_specific_models_and_streaming(self):
        requested=[]
        async def handler(request):
            if request.url.path=='/v1/models': return httpx.Response(200,json={'data':[{'id':'a'},{'id':'b'}]})
            import json
            value=json.loads(request.content);requested.append(value['model'])
            return httpx.Response(200,headers={'content-type':'text/event-stream'},content=(
                'data: {"choices":[{"delta":{"content":"译文"},"finish_reason":null}]}\n\n'
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                'data: [DONE]\n\n').encode())
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for model in ('a','b'):
                runtime=KernelRuntime(OpenAIBackend('http://mock',model,client=client),max_inflight_requests=1)
                result=await runtime.scheduler.translate_block({'id':model,'src':'text'},'zh')
                self.assertEqual(result.dst,'译文');self.assertIsNone(result.error)
                await runtime.backend.close()
        self.assertEqual(requested,['a','b'])
