import unittest
from unittest.mock import patch

class BudgetTests(unittest.TestCase):
    def test_exhausted_budget_requests_split(self):
        from yi.domain import llm
        with patch('yi.domain.llm.slot_ctx',return_value=1024):
            with self.assertRaises(llm.LLMTruncatedError):
                llm._output_budget('a'*1800,'s'*20)

    def test_output_never_exceeds_remaining_estimate(self):
        from yi.domain import llm
        with patch('yi.domain.llm.slot_ctx',return_value=1024):
            text='a'*400;system='s'*200
            remaining=1024-int(len(system)*.8)-int(len(text)*.55)-64
            self.assertLessEqual(llm._output_budget(text,system),remaining)

    def test_zero_offload_is_not_reported_as_gpu(self):
        import tempfile
        from pathlib import Path
        from yi.domain import llm
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'engine.log'
            with patch('yi.domain.llm.LLAMA_LOG',path):
                path.write_text('load_tensors: offloaded 0/25 layers to GPU\n')
                self.assertFalse(llm._gpu_from_log(0))
                path.write_text('load_tensors: offloaded 25/25 layers to GPU\n')
                self.assertTrue(llm._gpu_from_log(0))

