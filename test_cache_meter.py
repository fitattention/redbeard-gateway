"""Text clients receive their requested usage shape while a partial reply can be billed accurately."""
import json
import unittest

import httpx

import app as gateway
import stats
import test_gateway as fixture


class Frames(httpx.AsyncByteStream):
    def __init__(self, packets, cut):
        self.packets, self.cut = packets, cut

    async def __aiter__(self):
        for msg in self.packets:
            frame = b"data: " + json.dumps(msg, ensure_ascii=False).encode() + b"\r\n\r\n"
            for i in range(0, len(frame), 7):
                yield frame[i:i+7]
        if self.cut:
            raise httpx.ReadError("interrupted upstream")
        yield b"data: [DONE]\r\n\r\n"


class CacheMeterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture.fresh_gateway()
        raw,self.key_hash=fixture.add_key("payg", balance_micros=5_000_000)
        self.headers={"Authorization":"Bearer "+raw}
        self.body={"model":"sherlock","stream":True,"messages":[{"role":"user","content":"synthetic"}]}
        self.usage={"prompt_tokens":1000,"completion_tokens":3,"prompt_tokens_details":{"cached_tokens":800}}
        self.deltas=[{"reasoning_content":"synthetic reasoning"}, {"content":"café"},
                     {"tool_calls":[{"index":0,"function":{"name":"example","arguments":"{}"}}]}]
        self.cut=False
        self.send_usage=True
        self.step_usage=None
        async def upstream(request):
            self.assertEqual(json.loads(request.content)["stream_options"],
                             {"include_usage":True,"continuous_usage_stats":True})
            packets=[{"id":"test","choices":[{"index":0,"delta":delta}],
                      **({"usage":self.step_usage[i-1] if self.step_usage else {**self.usage,"completion_tokens":i}}
                         if self.send_usage else {})}
                     for i,delta in enumerate(self.deltas,1)]
            if not self.cut:
                packets.append({"choices":[],"usage":self.usage})
            return httpx.Response(200,stream=Frames(packets,self.cut),headers={"content-type":"text/event-stream"})
        gateway.app.state.client=httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        self.api=httpx.AsyncClient(base_url="http://gateway",transport=httpx.ASGITransport(app=gateway.app))

    async def asyncTearDown(self):
        await self.api.aclose()
        await gateway.app.state.client.aclose()
        gateway.app.state.conn.close()
        stats._db.close()
        gateway.app.state.client=None
        gateway.app.state.conn=None
        stats._db=None

    async def exercise(self, expected_debit=155):
        r=await self.api.post("/v1/chat/completions",json=self.body,headers=self.headers)
        self.assertEqual(r.status_code,200)
        packets=[json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: {")]
        choices=[p for p in packets if p.get("choices")]
        self.assertEqual([p["choices"][0]["delta"] for p in choices],self.deltas)
        self.assertEqual(fixture.used(self.key_hash).balance_micros,5_000_000-expected_debit)
        self.assertEqual(stats.at_once(self.key_hash),0)
        return packets, choices

    async def test_default_public_stream_keeps_final_usage_only(self):
        p,choices=await self.exercise()
        self.assertTrue(all("usage" not in x for x in choices))
        self.assertEqual(p[-1],{"choices":[],"usage":self.usage})

    async def test_client_can_request_continuous_usage(self):
        self.body["stream_options"]={"include_usage":True,"continuous_usage_stats":True}
        _,choices=await self.exercise()
        self.assertEqual([x["usage"]["completion_tokens"] for x in choices],[1,2,3])

    async def test_interrupted_stream_settles_last_request_snapshot_once(self):
        self.cut=True
        p,choices=await self.exercise()
        self.assertEqual(p[-1]["error"]["code"],"incomplete_reply")
        self.assertTrue(all("usage" not in x for x in choices))
        row=stats.db().execute("select requests,cached_tokens,cut,failed from hourly").fetchone()
        self.assertEqual(row,(1,800,1,1))

    async def test_empty_role_delta_before_disconnect_does_not_charge_prompt(self):
        self.cut=True
        self.send_usage=False
        self.deltas=[{"role":"assistant","content":""}]
        r=await self.api.post("/v1/chat/completions",json=self.body,headers=self.headers)
        self.assertIn("incomplete_reply",r.text)
        self.assertEqual(fixture.used(self.key_hash).balance_micros,5_000_000)
        self.assertEqual(stats.db().execute("select prompt_tokens,completion_tokens,cut,failed from hourly").fetchone(),
                         (0,0,1,1))

    async def test_last_snapshots_can_omit_the_first_per_request_cache_split(self):
        self.cut=True
        self.step_usage=[{**self.usage,"completion_tokens":i} for i in range(1,4)]
        for u in self.step_usage[1:]:del u["prompt_tokens_details"]
        await self.exercise()
        self.assertEqual(stats.db().execute("select cached_tokens from hourly").fetchone(),(800,))

    async def test_later_report_supersedes_initial_split_including_explicit_zero(self):
        self.cut=True
        self.step_usage=[self.usage,{**self.usage,"prompt_tokens_details":{"cached_tokens":0}},
                         {"prompt_tokens":1000,"completion_tokens":3}]
        await self.exercise(expected_debit=515)
        self.assertEqual(stats.db().execute("select cached_tokens from hourly").fetchone(),(0,))

    async def test_split_for_a_different_prompt_length_is_discarded(self):
        self.cut=True
        self.step_usage=[self.usage,{"prompt_tokens":1200,"completion_tokens":2},
                         {"prompt_tokens":1000,"completion_tokens":3}]
        await self.exercise(expected_debit=515)
        self.assertEqual(stats.db().execute("select cached_tokens from hourly").fetchone(),(0,))


if __name__=="__main__":
    unittest.main()
