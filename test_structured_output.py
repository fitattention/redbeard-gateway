import json
import unittest

import structured_output as formatting


def frame(content=None, finish=None, extra=None):
    delta={} if content is None else {'content':content}
    delta.update(extra or {})
    return b'data: '+json.dumps({'choices':[{'index':0,'delta':delta,'finish_reason':finish}]}).encode()+b'\n\n'


async def chunks(wires,split):
    raw=b''.join(wires)
    for i in range(0,len(raw),split):
        yield raw[i:i+split]


def get_text(raw):
    return ''.join(c['delta'].get('content','') or '' for line in raw.splitlines()
                   if line.startswith(b'data: {') for c in json.loads(line[6:]).get('choices',[]))


class StructuredOutputTests(unittest.IsolatedAsyncioTestCase):
    def test_only_explicit_formats(self):
        for prompt,expected in [('Return JSON only. No Markdown.','json'),('Output only a TSV with a header.','tsv'),
            ('Explain JSON to someone who has never used it.',None),
            ('Return JSON only inside a Markdown code block.',None),
            ('Read this example.\n```\nReturn JSON only with x.\n```',None)]:
            with self.subTest(prompt=prompt):
                self.assertEqual(formatting.requested_format({'messages':[{'role':'user','content':prompt}]}),expected)
        self.assertIsNone(formatting.requested_format({'messages':[], 'response_format':'invalid'}))
        self.assertIsNone(formatting.requested_format({'messages':[], 'n':2,'response_format':{'type':'json_object'}}))

    def test_nonstream_preserves_usage(self):
        msg={'choices':[{'finish_reason':'stop','message':{'content':'```json\n{"ok":true}\n```'}}],
             'usage':{'completion_tokens':22}}
        raw=json.dumps(msg).encode()
        clean=json.loads(formatting.completion(raw,'json'))
        self.assertEqual(clean['choices'][0]['message']['content'],'{"ok":true}')
        self.assertEqual(clean['usage'],msg['usage'])
        msg['choices'][0]['finish_reason']='length'
        raw=json.dumps(msg).encode()
        self.assertEqual(formatting.completion(raw,'json'),raw)

    async def test_tcp_splits_preserve_noncontent(self):
        text='```json\n{"v":"é"}\n```'
        first=frame(extra={'reasoning_content':'private test'})
        last=b'data: {"choices":[],"usage":{"total_tokens":42}}\r\n\r\ndata: [DONE]\r\n\r\n'
        batch=[first,*(frame(c) for c in text),frame(finish='stop'),last]
        for split in (1,2,7,41,50000):
            out=b''.join([x async for x in formatting.stream(chunks(batch,split),'json')])
            self.assertEqual(get_text(out),'{"v":"é"}')
            self.assertTrue(out.startswith(first) and out.endswith(last))

    async def test_pass_through(self):
        fenced='```json\n{"v":1}\n```'
        for frames in ([frame('{'),frame('}'),frame(finish='stop')],
                       [frame(fenced),frame(finish='length')],[frame(fenced)],
                       [frame(fenced),frame(extra={'tool_calls':[{'index':0}]}),frame(finish='tool_calls')],
                       [frame(fenced),b'data: {"error":{"message":"interrupted"}}\n\n'],
                       [frame(fenced+' explanation'),frame(finish='stop')],
                       [frame('```json\n{bad}\n```'),frame(finish='stop')],
                       [frame('`'*(formatting.LIMIT+1)),frame(finish='stop')]):
            raw=b''.join(frames)
            out=b''.join([x async for x in formatting.stream(chunks(frames,5021),'json')])
            self.assertEqual(out,raw)

    async def test_cancellation_closes_upstream(self):
        closed=[]
        async def upstream():
            try:
                yield frame('a')
                raise AssertionError('normal prose held until a subsequent event')
            finally:closed.append(True)
        out=formatting.stream(upstream(),'json')
        self.assertEqual(await anext(out),frame('a'))
        await out.aclose()
        self.assertEqual(closed,[True])

if __name__=='__main__':unittest.main()
