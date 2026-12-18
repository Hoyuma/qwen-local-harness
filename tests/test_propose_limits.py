"""Proposal limits and stream termination without a running model."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from qwen_local_harness import qwen_propose


class ProposalLimitsTests(unittest.TestCase):
    def test_long_proposal_is_accepted(self):
        proposal = "x" * 2000
        self.assertEqual(qwen_propose.validate(json.dumps({"summary": "ok", "proposal": proposal}))["proposal"], proposal)

    def test_output_limit_is_reported_as_length(self):
        events = [
            {"choices": [{"finish_reason": "length", "delta": {"content": '{"summary":'}}]},
            {"choices": [], "usage": {"completion_tokens": 2048}},
        ]
        stream = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events) + b"data: [DONE]\n\n"
        with patch.object(qwen_propose, "request", side_effect=[{"prompt": "x"}, {"tokens": [1]}]), \
                patch.object(qwen_propose, "open_request", return_value=contextlib.nullcontext(io.BytesIO(stream))):
            result = qwen_propose.infer([], "model", 8192, "off", 2048, 10)
        self.assertEqual(result["status"], "length")
        self.assertEqual(result["finish"], "length")
        self.assertEqual(result["usage"]["completion_tokens"], 2048)
        self.assertIn("seconds", result)


if __name__ == "__main__":
    unittest.main()
