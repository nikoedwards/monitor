import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from server import ai


class Stream(io.BytesIO):
    headers = {"Content-Type": "text/event-stream"}


def event(kind, **values):
    return b"data: " + json.dumps({"type": kind, **values}, ensure_ascii=False).encode() + b"\n\n"


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.seen = []
        token = ai.publish_finding.set(self.seen.append)
        self.addCleanup(ai.publish_finding.reset, token)
        cfg = patch.object(ai, "get_config", return_value={"llm_api_key": "test", "llm_base_url": "http://model.test"})
        cfg.start()
        self.addCleanup(cfg.stop)
        self.evidence = {"evidence": {"current.social": {"text": "两条帖子讨论录音快捷键"}}}
        self.card = {"title": "社群讨论录音快捷键", "evidence_ids": ["current.social"]}

    def test_verified_card_visible_before_final_message_and_incomplete_stream_fails(self):
        first = event("content_block_start", index=0, content_block={"type": "text", "text": ""})
        wrong = {"title": "未核实", "evidence_ids": ["invented"]}
        prefix = '{"nested":' + json.dumps({"findings": [self.card]}) + ',"findings":[' + json.dumps(wrong) + ','
        def delta(text):
            return event("content_block_delta", index=0, delta={"type": "text_delta", "text": text})
        data = first + delta(prefix) + delta(json.dumps(self.card)[:-1]) + delta("}") + delta("]}")
        def respond(request, timeout):
            self.assertTrue(json.loads(request.data)["stream"])
            return Stream(data)
        with patch.object(ai, "urlopen", side_effect=respond), self.assertRaises(ai.LlmError):
            ai.summarize_marketing_overview(None, self.evidence)
        self.assertEqual([{"title": self.card["title"], "sources": ["两条帖子讨论录音快捷键"]}], self.seen)
        with patch.object(ai, "urlopen", return_value=Stream(data + event("message_stop"))):
            final = ai.summarize_marketing_overview(None, self.evidence)
        self.assertEqual(self.seen[-1]["title"], final["findings"][0]["title"])

    def test_explicit_stream_rejection_retries_once_as_regular_json(self):
        flags = []
        def respond(request, timeout):
            flags.append(json.loads(request.data).get("stream", False))
            if flags[-1]:
                raise HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(b"stream is unsupported"))
            return io.BytesIO(json.dumps({"content": json.dumps({"findings": [self.card]})}).encode())
        with patch.object(ai, "urlopen", side_effect=respond):
            final = ai.summarize_marketing_overview(None, self.evidence)
        self.assertEqual([True, False], flags)
        self.assertEqual(self.card["title"], final["summary"])
        self.assertEqual([], self.seen)
