"""
Unit tests for VcfReader with malaria multi-allelic and indel datasets.
"""

import sys
import os
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

try:
    import cyvcf2  # noqa: F401
    CYVCF2_AVAILABLE = True
except ImportError:
    CYVCF2_AVAILABLE = False

from vcfscape.core.vcf_reader import VcfReader

DEMO_VCF = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "examples", "pf3d7_surveillance_demo.vcf")
)


@unittest.skipUnless(CYVCF2_AVAILABLE, "cyvcf2 not installed in this environment")
class TestVcfReader(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.reader = VcfReader(DEMO_VCF)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "reader") and cls.reader is not None:
            cls.reader.close()

    def test_samples_loaded(self):
        self.assertEqual(len(self.reader.samples), 24)
        self.assertIn("KL_001", self.reader.samples)
        self.assertIn("AS_001", self.reader.samples)
        self.assertIn("BS_001", self.reader.samples)

    def test_variant_counts(self):
        records = self.reader.get_records()
        self.assertGreaterEqual(len(records), 10)

    def test_multiallelic_parsing(self):
        # Find k13 C580Y with ALT T,A
        k13 = None
        for r in self.reader.get_records():
            if r.pos == 1725259:
                k13 = r
                break
        self.assertIsNotNone(k13)
        self.assertTrue(k13.is_multiallelic)
        self.assertEqual(k13.alt, ["T", "A"])
        self.assertEqual(k13.num_alleles, 3)
        self.assertIsNotNone(k13.drug_annotation)
        self.assertEqual(k13.drug_annotation.drug, "Artemisinin")

    def test_complex_indel_parsing(self):
        # Find microsatellite poly indel
        indel = None
        for r in self.reader.get_records():
            if r.pos == 974200:
                indel = r
                break
        self.assertIsNotNone(indel)
        self.assertTrue(indel.is_indel)
        self.assertTrue(indel.is_multiallelic)
        self.assertEqual(indel.var_type, "Multi-Allelic INDEL")
        self.assertEqual(len(indel.alt), 3)

    def test_filtering(self):
        # Filter for only drug resistant loci
        drug_vars = self.reader.filter_records(variant_type="DRUG_RESISTANT")
        self.assertGreater(len(drug_vars), 0)
        for v in drug_vars:
            self.assertIsNotNone(v.drug_annotation)


class TestSamplePayloadExtraction(unittest.TestCase):
    """Tests flattened _sample_payload_from_cyvcf2 loop across genotype/FORMAT edge cases."""

    def test_sample_payload_edge_cases(self):
        from vcfscape.core.vcf_reader import _sample_payload_from_cyvcf2

        class _FakeArray:
            def __init__(self, data):
                self._data = data

            def reshape(self, _shape):
                return self

            def tolist(self):
                return self._data

        class _FakeVariant:
            FORMAT = ["GT", "DP", "AD", "GQ"]
            INFO = {"DP": 120}
            genotypes = [
                [0, 1, False],       # unphased diploid het
                [1, 0, True],        # phased diploid het
                [-1, -1, False],     # missing diploid
                [1],                 # haploid alt
                [0, 1, 2, True],     # phased triploid
                [],                  # empty alleles
            ]

            def format(self, tag):
                if tag == "DP":
                    return _FakeArray([25, -1, 10, 42, 30, 0])
                if tag == "GQ":
                    return _FakeArray([99, 50, -1, 80, 70, 0])
                if tag == "AD":
                    return _FakeArray([[10, 15], [0, 0], [-1, -1], [0, 42], [10, 10, 10], []])
                return None

        samples = ["S1", "S2", "S3", "S4", "S5", "S6", "S7"]
        payload = _sample_payload_from_cyvcf2(_FakeVariant(), samples)
        sd = payload["sample_data"]
        gt = payload["genotypes"]

        self.assertEqual(sd["S1"], {"GT": "0/1", "DP": 25, "AD": "10,15", "GQ": 99})
        self.assertEqual(gt["S1"], (0, 1))
        self.assertEqual(sd["S2"], {"GT": "1|0", "DP": ".", "AD": "0,0", "GQ": 50})
        self.assertEqual(gt["S2"], (1, 0))
        self.assertEqual(sd["S3"], {"GT": "./.", "DP": 10, "AD": ".", "GQ": "."})
        self.assertEqual(gt["S3"], (-1, -1))
        self.assertEqual(sd["S4"], {"GT": "1", "DP": 42, "AD": "0,42", "GQ": 80})
        self.assertEqual(gt["S4"], (1,))
        self.assertEqual(sd["S5"], {"GT": "0|1|2", "DP": 30, "AD": "10,10,10", "GQ": 70})
        self.assertEqual(gt["S5"], (0, 1, 2))
        self.assertEqual(sd["S6"], {"GT": ".", "DP": 0, "AD": ".", "GQ": 0})
        self.assertEqual(gt["S6"], (-1,))
        self.assertEqual(sd["S7"], {"GT": "./.", "DP": ".", "AD": ".", "GQ": "."})
        self.assertEqual(gt["S7"], (-1,))


if __name__ == "__main__":
    unittest.main()
