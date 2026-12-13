"""Numerical regression tests in the optional runtime, never SpritePipeline.

Run: work/visual-structure-runtime/venv/bin/python -m unittest discover -s Tools/VisualStructure
No SAM checkpoint, network or paid provider required.
"""
import os
import unittest
from unittest.mock import patch

import torch
import torch.nn.functional as F

from compute import inference_context


class BoundedMathChecks:
    def test_attention_preserves_keys_masks_and_restores_after_error(self):
        torch.manual_seed(17)
        # More than 4,194,304 score elements forces multiple query chunks.
        q, k, v = [torch.randn(shape) for shape in [(2, 2, 73, 32), (2, 2, 17000, 32), (2, 2, 17000, 16)]]
        original = F.scaled_dot_product_attention
        for kind in ['none', 'boolean', 'additive']:
            mask = None if kind == 'none' else torch.ones((73, 17000), dtype=torch.bool)
            if mask is not None:
                mask[0] = False
                mask[:, 2::3] = False
                if kind == 'additive':
                    mask = torch.zeros(mask.shape).masked_fill(~mask, -float('inf'))
            expected = original(q, k, v, attn_mask=mask)
            with inference_context(torch, self.device, torch.nn.Identity()):
                actual = F.scaled_dot_product_attention(q.to(self.device), k.to(self.device), v.to(self.device),
                    attn_mask=mask.to(self.device) if mask is not None else None).cpu()
            torch.testing.assert_close(actual, expected, atol=2e-5, rtol=2e-4)
            self.assertIs(F.scaled_dot_product_attention, original)
        with self.assertRaisesRegex(RuntimeError, 'fixture failure'):
            with inference_context(torch, self.device, torch.nn.Identity()):
                raise RuntimeError('fixture failure')
        self.assertIs(F.scaled_dot_product_attention, original)

    def test_channels_last_pool_matches_cpu_without_cpu_fallback(self):
        torch.manual_seed(19)
        # This is the layout used by Hiera do_pool, including its qkv views.
        values = torch.randn(7, 14, 14, 192)
        nchw = values.permute(0, 3, 1, 2)
        model = torch.nn.Sequential(torch.nn.MaxPool2d(2, stride=2))
        expected = model(nchw)
        with inference_context(torch, self.device, model):
            actual = model(nchw.to(self.device)).cpu()
        torch.testing.assert_close(actual, expected, rtol=0, atol=0)
        self.assertEqual(len(model[0]._forward_pre_hooks), 0)


@unittest.skipUnless(torch.backends.mps.is_available(), 'Apple GPU unavailable')
class MPSComputeTests(BoundedMathChecks, unittest.TestCase):
    device = 'mps'


@unittest.skipUnless(torch.cuda.is_available(), 'CUDA unavailable')
class CoipCudaComputeTests(BoundedMathChecks, unittest.TestCase):
    device = 'cuda'

    def setUp(self):
        self.enterContext(patch.dict(os.environ, FORGE_COIP_SAM_POLICY='replay_v1'))

    def test_no_patch_for_unrelated_jobs(self):
        original = F.scaled_dot_product_attention
        with patch.dict(os.environ, FORGE_COIP_SAM_POLICY=''):
            with inference_context(torch, self.device, torch.nn.Identity()):
                self.assertIs(F.scaled_dot_product_attention, original)


if __name__ == '__main__':
    unittest.main()
