"""Instance-scoped OpenAI-compatible backend; no global model/service mutation."""
from __future__ import annotations
import asyncio
import json


class OpenAIBackend:
    def __init__(self, url, model_id, *, api_key=None, client=None, max_output_tokens=1600):
        import httpx
        self.url = url.rstrip('/')
        self.model_id = model_id
        self.max_output_tokens = max_output_tokens
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(timeout=180,trust_env=False,
            headers={'Authorization': 'Bearer '+api_key} if api_key else {})

    async def ensure_ready(self):
        from .scheduling import _TransientError
        import httpx
        try:
            response = await self.client.get(self.url+'/v1/models')
            response.raise_for_status()
        except (httpx.TransportError, httpx.HTTPStatusError) as error:
            raise _TransientError(str(error)) from error
        models = [m['id'] for m in response.json().get('data',[])]
        if self.model_id not in models:
            raise RuntimeError(f'服务未提供模型 {self.model_id}')

    def split_chunks(self,text,max_len=650):
        # Default adapter can be replaced with a tokenizer-aware backend.
        return [text[i:i+max_len] for i in range(0,len(text),max_len)]

    async def translate_stream(self,text,target,terms,on_delta,*,context=None):
        from .scheduling import _PermanentError, _TransientError, _TruncatedError
        import httpx
        system=f'Translate the user text into {target}. Return only the translation. Preserve numbers, formulas and citations.'
        if terms:
            system+='\nGlossary: '+json.dumps(terms,ensure_ascii=False)
        if context:
            system+='\nPrevious translation, for context only: '+context
        payload=dict(model=self.model_id,messages=[dict(role='system',content=system),dict(role='user',content=text)],
                     stream=True,temperature=.1,max_tokens=self.max_output_tokens)
        pieces=[];finish=None
        try:
            async with self.client.stream('POST',self.url+'/v1/chat/completions',json=payload) as response:
                if response.status_code in (408,429) or response.status_code>=500:
                    raise _TransientError(f'模型服务 HTTP {response.status_code}')
                if response.status_code!=200:
                    raise _PermanentError(f'模型服务 HTTP {response.status_code}')
                async for line in response.aiter_lines():
                    if not line.startswith('data:'): continue
                    value=line[5:].strip()
                    if value=='[DONE]': break
                    obj=json.loads(value)
                    for choice in obj.get('choices',[]):
                        finish=choice.get('finish_reason') or finish
                        piece=choice.get('delta',{}).get('content') or ''
                        if piece:
                            pieces.append(piece);await on_delta(piece)
        except (httpx.TransportError, json.JSONDecodeError) as error:
            raise _TransientError(str(error)) from error
        if finish=='length': raise _TruncatedError(''.join(pieces))
        if finish is None: raise _TransientError('模型流提前结束')
        return ''.join(pieces).strip()

    async def close(self):
        if self._owns_client: await self.client.aclose()
