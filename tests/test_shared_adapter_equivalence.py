"""Legacy/shared phase alignment and real numerical outputs for all adapter paths."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from shared_adapter_equivalence import run_case


class SharedAdapterEquivalenceTests(unittest.TestCase):
    def test_carry_samples_and_real_phase_kernels_are_exact(self):
        result=run_case('carry')
        self.assertTrue(all(row['exact_preparation_sample_and_kernel_equality'] for row in result.values()))

    def test_value_samples_and_real_phase_kernels_are_exact(self):
        result=run_case('value')
        self.assertTrue(all(row['exact_preparation_sample_and_kernel_equality'] for row in result.values()))

    def test_panel_samples_and_real_phase_kernels_are_exact(self):
        result=run_case('panel')
        self.assertTrue(all(row['exact_preparation_sample_and_kernel_equality'] for row in result.values()))
