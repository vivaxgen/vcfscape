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

        # Verify Mapping contract compatibility (iteration, len, contains, items, dict)
        self.assertEqual(len(sd), 7)
        self.assertIn("S1", sd)
        self.assertNotIn("MISSING", sd)
        self.assertIsNone(sd.get("MISSING"))
        self.assertEqual(list(sd.keys()), samples)
        self.assertEqual(dict(payload["depths"]), {"S1": 25, "S2": 0, "S3": 10, "S4": 42, "S5": 30, "S6": 0, "S7": 0})
        self.assertEqual(payload["ad"]["S1"], [10, 15])
        self.assertEqual(payload["ad"]["S3"], [])

    def test_lazy_payload_prefers_genotype_array_and_decodes_on_demand(self):
        from vcfscape.core.vcf_reader import _sample_payload_from_cyvcf2

        class _FakeNumpyLike:
            def __init__(self, rows, shape=None):
                self._rows = rows
                self.shape = shape if shape is not None else (len(rows),)

            def reshape(self, _shape):
                return self

            def __getitem__(self, idx):
                return self._rows[idx]

        class _CountingRows:
            def __init__(self, rows):
                self._rows = rows
                self.shape = (len(rows), len(rows[0]) if rows else 0)
                self.accessed = []

            def __getitem__(self, idx):
                self.accessed.append(idx)
                return self._rows[idx]

        gt_rows = _CountingRows([
            [0, 1, 0],   # S1: unphased diploid 0/1
            [1, -2, 0],  # S2: haploid padded with vector-end -2 -> "1"
            [1, 0, 1],   # S3: phased diploid 1|0
        ])

        class _FakeGenotype:
            def array(self):
                return gt_rows

        class _FakeVariant:
            FORMAT = ["GT", "DP", "AD", "GQ"]
            INFO = {"DP": 60}
            genotype = _FakeGenotype()

            def format(self, tag):
                if tag == "DP":
                    return _FakeNumpyLike([12, 20, 30], shape=(3,))
                if tag == "GQ":
                    return _FakeNumpyLike([90, 80, 70], shape=(3,))
                if tag == "AD":
                    return _FakeNumpyLike([[5, 7], [0, 20], [10, 20]], shape=(3, 2))
                return None

        payload = _sample_payload_from_cyvcf2(_FakeVariant(), ["S1", "S2", "S3"])
        # No sample row decoded until accessed
        self.assertEqual(gt_rows.accessed, [])

        # Accessing S2 decodes only S2 (and handles -2 vector-end padding cleanly)
        self.assertEqual(payload["sample_data"].get("S2"), {"GT": "1", "DP": 20, "AD": "0,20", "GQ": 80})
        self.assertEqual(gt_rows.accessed, [1])
        # Repeated access is memoized
        self.assertEqual(payload["genotypes"]["S2"], (1,))
        self.assertEqual(gt_rows.accessed, [1])
        self.assertEqual(payload["sample_data"]["S3"]["GT"], "1|0")
        self.assertEqual(gt_rows.accessed, [1, 2])


class TestTabixHandle2Optimizations(unittest.TestCase):
    """Tests POS-first filtering, mid-scan cancellation, persistent handle reuse, and debounce."""

    def _make_stub_reader(self, sites, samples):
        import threading
        from vcfscape.core.indexer import RecordLruCache

        r = VcfReader.__new__(VcfReader)
        r.filepath = "/fake/test.vcf.gz"
        r.has_tabix = True
        r.samples = list(samples)
        r._sample_to_idx = {s: i for i, s in enumerate(samples)}
        r._site_records = list(sites)
        r._site_lock = threading.RLock()
        r._sample_cache = RecordLruCache(maxsize=100)
        r._sample_cond = threading.Condition()
        r._pending_indices = None
        r._priority_indices = set()
        r._priority_version = 0
        r._hydrate_debounce_s = 0.03
        r._stop_event = threading.Event()
        r._stop_workers = False
        r._hydration_callbacks = []
        return r

    def test_pos_first_filter_skips_ref_alt_on_bystander_records(self):
        from vcfscape.core.vcf_reader import _MinimalSite

        sites = [
            _MinimalSite("Pf3D7_01_v3", 100, "r0", "A", ("T",), 50.0, "PASS"),
            _MinimalSite("Pf3D7_01_v3", 120, "r1", "G", ("C",), 50.0, "PASS"),
        ]
        reader = self._make_stub_reader(sites, ["S0"])

        class _GuardVariant:
            def __init__(self, pos, ref, alt):
                self.POS = pos
                self._ref = ref
                self._alt = alt
                self.FORMAT = ["GT"]
                self.INFO = {}
                self.genotypes = [[0, 1, False]]
                self.ref_reads = 0
                self.alt_reads = 0

            @property
            def REF(self):
                self.ref_reads += 1
                return self._ref

            @property
            def ALT(self):
                self.alt_reads += 1
                return self._alt

            def format(self, _tag):
                return None

        bystander = _GuardVariant(105, "C", ["G"])
        hit = _GuardVariant(120, "G", ["C"])

        class _FakeTabixVcf:
            def __init__(self):
                self.closed = False

            def __call__(self, _region):
                return [bystander, hit]

            def close(self):
                self.closed = True

        fake_vcf = _FakeTabixVcf()
        hydrated = reader._hydrate_indices_tabix([1], tabix_vcf=fake_vcf)
        self.assertEqual(hydrated, [1])
        self.assertEqual(bystander.ref_reads, 0)
        self.assertEqual(bystander.alt_reads, 0)
        self.assertGreaterEqual(hit.ref_reads, 1)
        self.assertGreaterEqual(hit.alt_reads, 1)
        # Caller-owned handle must NOT be closed by _hydrate_indices_tabix
        self.assertFalse(fake_vcf.closed)

    def test_mid_scan_cancellation_stops_on_priority_version_change(self):
        from vcfscape.core.vcf_reader import _MinimalSite

        sites = [
            _MinimalSite("Pf3D7_01_v3", 100, "r0", "A", ("T",), 50.0, "PASS"),
            _MinimalSite("Pf3D7_01_v3", 110, "r1", "A", ("T",), 50.0, "PASS"),
        ]
        reader = self._make_stub_reader(sites, ["S0"])
        reader._priority_version = 1

        class _V:
            FORMAT = ["GT"]
            INFO = {}
            genotypes = [[0, 1, False]]

            def __init__(self, pos):
                self.POS = pos
                self.REF = "A"
                self.ALT = ["T"]

            def format(self, _tag):
                return None

        visited = []

        def _gen(_region):
            visited.append(100)
            yield _V(100)
            # Simulate a newer scroll request superseding this scan
            reader._priority_version = 2
            visited.append(110)
            yield _V(110)

        class _FakeTabixVcf:
            def __call__(self, region):
                return _gen(region)

        hydrated = reader._hydrate_indices_tabix(
            [0, 1],
            tabix_vcf=_FakeTabixVcf(),
            cancel_version=1,
        )
        self.assertEqual(hydrated, [0])
        self.assertEqual(visited, [100, 110])
        self.assertFalse(reader._sample_cache.contains(1))

    def test_indexed_worker_reuses_handle_coalesces_burst_and_closes_on_stop(self):
        import threading
        import time
        from unittest import mock
        from vcfscape.core.vcf_reader import _MinimalSite

        sites = [
            _MinimalSite("Pf3D7_01_v3", 100 + i * 10, f"r{i}", "A", ("T",), 50.0, "PASS")
            for i in range(6)
        ] + [
            _MinimalSite("Pf3D7_02_v3", 500, "r6", "G", ("C",), 50.0, "PASS")
        ]
        reader = self._make_stub_reader(sites, ["S0"])
        reader._hydrate_debounce_s = 0.04

        class _V:
            FORMAT = ["GT"]
            INFO = {}
            genotypes = [[0, 1, False]]

            def __init__(self, pos, ref="A", alt=None):
                self.POS = pos
                self.REF = ref
                self.ALT = alt if alt is not None else ["T"]

            def format(self, _tag):
                return None

        opened = []
        queried_regions = []
        hydrated_events = []
        first_done = threading.Event()
        second_done = threading.Event()

        class _FakeTabixVcf:
            def __init__(self, _path):
                self.closed = False
                opened.append(self)

            def __call__(self, region):
                queried_regions.append(region)
                chrom, bounds = region.split(":")
                if "-" in bounds:
                    lo, hi = map(int, bounds.split("-"))
                    return [_V(s.pos, s.ref, list(s.alt)) for s in sites if s.chrom == chrom and lo <= s.pos <= hi]
                lo = int(bounds)
                return [_V(s.pos, s.ref, list(s.alt)) for s in sites if s.chrom == chrom and s.pos >= lo]

            def close(self):
                self.closed = True

        def _on_hydrated(idxs):
            hydrated_events.append(list(idxs))
            if 2 in idxs:
                first_done.set()
            if 6 in idxs:
                second_done.set()

        reader._hydration_callbacks.append(_on_hydrated)

        fake_cyvcf2 = mock.MagicMock()
        fake_cyvcf2.VCF.side_effect = _FakeTabixVcf

        with mock.patch("vcfscape.core.vcf_reader.cyvcf2", fake_cyvcf2):
            reader._start_sample_hydration_worker()
            try:
                # Rapid scroll burst should coalesce into a single Tabix query for [2] (+ silent prefetch 3..5)
                reader.request_sample_indices([0])
                time.sleep(0.005)
                reader.request_sample_indices([1])
                time.sleep(0.005)
                reader.request_sample_indices([2])
                self.assertTrue(first_done.wait(timeout=1.0))

                # Prefetched row 5 is already cached; requesting it triggers no extra query
                self.assertTrue(reader._sample_cache.contains(5))
                reader.request_sample_indices([5])

                # Second request on another chromosome reuses the exact same Tabix handle
                reader.request_sample_indices([6])
                self.assertTrue(second_done.wait(timeout=1.0))
            finally:
                reader._stop_workers = True
                reader._stop_event.set()
                with reader._sample_cond:
                    reader._sample_cond.notify_all()
                reader._sample_thread.join(timeout=1.0)

        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)
        self.assertEqual(len(queried_regions), 2)
        self.assertEqual(hydrated_events, [[2], [6]])

    def test_directional_prefetch_scaling_and_boundaries(self):
        from vcfscape.core.indexer import RecordLruCache
        from vcfscape.core.vcf_reader import _MinimalSite

        # 400 dense sites on chrom1 (10 bp apart) + 1 site after >10kb gap + 1 on chrom2
        sites = [
            _MinimalSite("Pf3D7_01_v3", 1000 + i * 10, f"r{i}", "A", ("T",), 50.0, "PASS")
            for i in range(400)
        ] + [
            _MinimalSite("Pf3D7_01_v3", 20000, "gap", "A", ("T",), 50.0, "PASS"),
            _MinimalSite("Pf3D7_02_v3", 100, "c2", "A", ("T",), 50.0, "PASS"),
        ]

        class _V:
            FORMAT = ["GT"]
            INFO = {}
            genotypes = [[0, 1, False]]

            def __init__(self, pos):
                self.POS = pos
                self.REF = "A"
                self.ALT = ["T"]

            def format(self, _tag):
                return None

        class _FakeTabixVcf:
            def __call__(self, region):
                chrom, bounds = region.split(":")
                lo, hi = map(int, bounds.split("-"))
                return [_V(s.pos) for s in sites if s.chrom == chrom and lo <= s.pos <= hi]

        # 1. visible_rows=20 -> prefetch_limit = max(200, 80) = 200
        reader = self._make_stub_reader(sites, ["S0"])
        reader._sample_cache = RecordLruCache(maxsize=2500)
        reader.set_visible_rows(20)
        hydrated = reader._hydrate_indices_tabix([10], tabix_vcf=_FakeTabixVcf())
        self.assertEqual(hydrated, [10])
        self.assertTrue(reader._sample_cache.contains(210))
        self.assertFalse(reader._sample_cache.contains(211))

        # 2. visible_rows=80 -> prefetch_limit = max(200, 320) = 320
        reader2 = self._make_stub_reader(sites, ["S0"])
        reader2._sample_cache = RecordLruCache(maxsize=2500)
        reader2.set_visible_rows(80)
        hydrated2 = reader2._hydrate_indices_tabix([10], tabix_vcf=_FakeTabixVcf())
        self.assertEqual(hydrated2, [10])
        self.assertTrue(reader2._sample_cache.contains(330))
        self.assertFalse(reader2._sample_cache.contains(331))

        # 3. Respects >10kb gap and chromosome boundary
        reader3 = self._make_stub_reader(sites, ["S0"])
        reader3._sample_cache = RecordLruCache(maxsize=2500)
        hydrated3 = reader3._hydrate_indices_tabix([395], tabix_vcf=_FakeTabixVcf())
        self.assertEqual(hydrated3, [395])
        self.assertTrue(reader3._sample_cache.contains(399))
        self.assertFalse(reader3._sample_cache.contains(400))  # >10kb gap
        self.assertFalse(reader3._sample_cache.contains(401))  # chrom boundary

        # 4. Respects 50kb span cap
        wide_sites = [
            _MinimalSite("Pf3D7_01_v3", i * 8000, f"w{i}", "A", ("T",), 50.0, "PASS")
            for i in range(10)
        ]
        reader4 = self._make_stub_reader(wide_sites, ["S0"])
        reader4._sample_cache = RecordLruCache(maxsize=2500)

        class _WideVcf:
            def __call__(self, region):
                chrom, bounds = region.split(":")
                lo, hi = map(int, bounds.split("-"))
                return [_V(s.pos) for s in wide_sites if s.chrom == chrom and lo <= s.pos <= hi]

        hydrated4 = reader4._hydrate_indices_tabix([0], tabix_vcf=_WideVcf())
        self.assertEqual(hydrated4, [0])
        # pos 48000 (idx 6) is within 50kb; pos 56000 (idx 7) exceeds 50kb
        self.assertTrue(reader4._sample_cache.contains(6))
        self.assertFalse(reader4._sample_cache.contains(7))

        # 5. Backward prefetch when scrolling up
        reader5 = self._make_stub_reader(sites[:300], ["S0"])
        reader5._sample_cache = RecordLruCache(maxsize=2500)
        reader5._focus_row = 250
        reader5.set_focus_row(240)  # sets _scroll_dir = -1
        reader5.set_visible_rows(10)
        hydrated5 = reader5._hydrate_indices_tabix([240], tabix_vcf=_FakeTabixVcf())
        self.assertEqual(hydrated5, [240])
        self.assertTrue(reader5._sample_cache.contains(40))
        self.assertFalse(reader5._sample_cache.contains(39))
        self.assertFalse(reader5._sample_cache.contains(241))

    def test_tabix_trace_env_flag_logs_metrics_and_summary(self):
        import tempfile
        from unittest import mock
        from vcfscape.core.vcf_reader import _MinimalSite, _create_tabix_tracer

        # Disabled by default
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VCFSCAPE_TABIX_TRACE", None)
            self.assertIsNone(_create_tabix_tracer())

        sites = [
            _MinimalSite("Pf3D7_01_v3", 100 + i * 10, f"r{i}", "A", ("T",), 50.0, "PASS")
            for i in range(4)
        ]

        class _V:
            FORMAT = ["GT"]
            INFO = {}
            genotypes = [[0, 1, False]]

            def __init__(self, pos):
                self.POS = pos
                self.REF = "A"
                self.ALT = ["T"]

            def format(self, _tag):
                return None

        class _FakeTabixVcf:
            def __call__(self, _region):
                return [_V(95), _V(100), _V(105), _V(110), _V(120), _V(130)]

        with tempfile.TemporaryDirectory() as td:
            log_path = os.path.join(td, "tabix.log")
            with mock.patch.dict(os.environ, {"VCFSCAPE_TABIX_TRACE": log_path}):
                tracer = _create_tabix_tracer()
                self.assertIsNotNone(tracer)
                reader = self._make_stub_reader(sites, ["S0"])
                reader._tabix_tracer = tracer
                reader._site_thread = None
                reader._sample_thread = None
                reader._count_callbacks = []
                reader._progress_callbacks = []
                hydrated = reader._hydrate_indices_tabix([0], tabix_vcf=_FakeTabixVcf())
                self.assertEqual(hydrated, [0])
                # Cache hit + miss accounting on request_sample_indices
                reader.request_sample_indices([0, 1, 2, 3])
                reader.close()

            with open(log_path, "r", encoding="utf-8") as fh:
                content = fh.read()

            self.assertIn("[tabix] call=1", content)
            self.assertIn("req=1/1", content)
            self.assertIn("prefetch=3", content)
            self.assertIn("bystanders=2", content)
            self.assertIn("[tabix-summary] calls=1", content)
            self.assertIn("cursor_reuses=0", content)
            self.assertIn("cache_hits=4", content)
            self.assertIn("cache_misses=0", content)

    def test_streaming_cursor_reuses_forward_resumes_after_cancel_and_reseeks(self):
        from vcfscape.core.indexer import RecordLruCache
        from vcfscape.core.vcf_reader import _MinimalSite

        # 300 dense sites on chrom1 (10 bp apart) + intermediate site + far site (>100kb jump) + chrom2 site
        sites = [
            _MinimalSite("Pf3D7_01_v3", 1000 + i * 10, f"r{i}", "A", ("T",), 50.0, "PASS")
            for i in range(300)
        ] + [
            _MinimalSite("Pf3D7_01_v3", 19_000, "mid", "A", ("T",), 50.0, "PASS"),
            _MinimalSite("Pf3D7_01_v3", 200_000, "far", "A", ("T",), 50.0, "PASS"),
            _MinimalSite("Pf3D7_02_v3", 100, "c2", "G", ("C",), 50.0, "PASS"),
        ]

        class _V:
            FORMAT = ["GT"]
            INFO = {}
            genotypes = [[0, 1, False]]

            def __init__(self, pos, ref="A", alt=None):
                self.POS = pos
                self.REF = ref
                self.ALT = alt if alt is not None else ["T"]

            def format(self, _tag):
                return None

        queries = []

        class _StreamingFakeVcf:
            def __call__(self, region):
                queries.append(region)
                chrom, bounds = region.split(":")
                lo = int(bounds.split("-")[0])
                return iter([_V(s.pos, s.ref, list(s.alt)) for s in sites if s.chrom == chrom and s.pos >= lo])

        reader = self._make_stub_reader(sites, ["S0"])
        reader._sample_cache = RecordLruCache(maxsize=2500)
        reader.set_visible_rows(10)
        vcf = _StreamingFakeVcf()
        cursor_state = [None]

        # 1. Initial forward scan opens cursor once (hydrates 0 + prefetches 1..200)
        h1 = reader._hydrate_indices_tabix([0], tabix_vcf=vcf, cursor_state=cursor_state)
        self.assertEqual(h1, [0])
        self.assertEqual(queries, ["Pf3D7_01_v3:1000"])
        self.assertTrue(reader._sample_cache.contains(200))
        self.assertIsNotNone(cursor_state[0])
        self.assertIsNotNone(cursor_state[0].pending_v)

        # 2. Next forward batch past prefetch reuses the exact same cursor (NO re-seek!)
        h2 = reader._hydrate_indices_tabix([201], tabix_vcf=vcf, cursor_state=cursor_state)
        self.assertEqual(h2, [201])
        self.assertEqual(len(queries), 1)
        self.assertTrue(reader._sample_cache.contains(299))

        # 3. Large forward jump (>100kb past buffered pending_pos 4000) re-seeks cleanly
        reader._sample_cache.clear()
        h3 = reader._hydrate_indices_tabix([301], tabix_vcf=vcf, cursor_state=cursor_state)
        self.assertEqual(h3, [301])
        self.assertEqual(len(queries), 2)
        self.assertEqual(queries[-1], "Pf3D7_01_v3:200000")

        # 4. Backward jump re-seeks cleanly
        reader._sample_cache.clear()
        h4 = reader._hydrate_indices_tabix([5], tabix_vcf=vcf, cursor_state=cursor_state)
        self.assertEqual(h4, [5])
        self.assertEqual(len(queries), 3)
        self.assertEqual(queries[-1], "Pf3D7_01_v3:1050")

        # 5. Chromosome change re-seeks cleanly
        h5 = reader._hydrate_indices_tabix([302], tabix_vcf=vcf, cursor_state=cursor_state)
        self.assertEqual(h5, [302])
        self.assertEqual(len(queries), 4)
        self.assertEqual(queries[-1], "Pf3D7_02_v3:100")

        # 6. Mid-scan cancellation buffers unprocessed variant so next forward call resumes without re-seeking
        cancel_sites = [
            _MinimalSite("Pf3D7_01_v3", 1000, "c0", "A", ("T",), 50.0, "PASS"),
            _MinimalSite("Pf3D7_01_v3", 1010, "c1", "A", ("T",), 50.0, "PASS"),
        ]
        cancel_queries = []

        class _CancelVcf:
            def __call__(self, region):
                cancel_queries.append(region)
                def _gen():
                    yield _V(1000)
                    reader2._priority_version = 2
                    yield _V(1010)
                return _gen()

        reader2 = self._make_stub_reader(cancel_sites, ["S0"])
        reader2._priority_version = 1
        cs2 = [None]
        hc = reader2._hydrate_indices_tabix([0, 1], tabix_vcf=_CancelVcf(), cancel_version=1, cursor_state=cs2)
        self.assertEqual(hc, [0])
        self.assertEqual(len(cancel_queries), 1)
        self.assertEqual(cs2[0].pending_pos, 1010)
        hr = reader2._hydrate_indices_tabix([1], tabix_vcf=_CancelVcf(), cancel_version=2, cursor_state=cs2)
        self.assertEqual(hr, [1])
        # Resumed from buffered variant with ZERO extra Tabix seek
        self.assertEqual(len(cancel_queries), 1)

    def test_trailing_debounce_extends_and_respects_max_wait(self):
        import threading
        import time
        from unittest import mock
        from vcfscape.core.vcf_reader import _MinimalSite

        sites = [
            _MinimalSite("Pf3D7_01_v3", 100 + i * 10, f"r{i}", "A", ("T",), 50.0, "PASS")
            for i in range(10)
        ]
        reader = self._make_stub_reader(sites, ["S0"])
        reader._hydrate_debounce_s = 0.04
        reader._hydrate_max_wait_s = 0.09
        reader._hydrate_seek_debounce_s = 0.04
        reader._hydrate_seek_max_wait_s = 0.09

        class _V:
            FORMAT = ["GT"]
            INFO = {}
            genotypes = [[0, 1, False]]

            def __init__(self, pos):
                self.POS = pos
                self.REF = "A"
                self.ALT = ["T"]

            def format(self, _tag):
                return None

        call_times = []
        first_call = threading.Event()

        class _FakeVcf:
            def __init__(self, _path):
                pass

            def __call__(self, region):
                call_times.append(time.monotonic())
                first_call.set()
                chrom, bounds = region.split(":")
                lo = int(bounds.split("-")[0])
                return [_V(s.pos) for s in sites if s.chrom == chrom and s.pos >= lo]

            def close(self):
                pass

        fake_cyvcf2 = mock.MagicMock()
        fake_cyvcf2.VCF.side_effect = _FakeVcf

        with mock.patch("vcfscape.core.vcf_reader.cyvcf2", fake_cyvcf2):
            reader._start_sample_hydration_worker()
            try:
                t0 = time.monotonic()
                # Push requests every 15ms (< 40ms debounce): trailing debounce delays past 40ms,
                # but max_wait_s (90ms) ensures the worker still fires during the burst.
                for idx in range(7):
                    reader.request_sample_indices([idx])
                    time.sleep(0.015)
                self.assertTrue(first_call.wait(timeout=1.0))
            finally:
                reader._stop_workers = True
                reader._stop_event.set()
                with reader._sample_cond:
                    reader._sample_cond.notify_all()
                reader._sample_thread.join(timeout=1.0)

        self.assertGreaterEqual(len(call_times), 1)
        elapsed = call_times[0] - t0
        self.assertGreaterEqual(elapsed, 0.055)
        self.assertLess(elapsed, 0.25)

    def test_seek_debounce_waits_for_pause_and_would_reuse_cursor(self):
        import threading
        import time
        from unittest import mock
        from vcfscape.core.vcf_reader import _MinimalSite, _TabixStreamCursor

        sites = [
            _MinimalSite("Pf3D7_01_v3", 1000 + i * 10, f"r{i}", "A", ("T",), 50.0, "PASS")
            for i in range(400)
        ] + [
            _MinimalSite("Pf3D7_02_v3", 100, "c2", "G", ("C",), 50.0, "PASS"),
        ]
        reader = self._make_stub_reader(sites, ["S0"])
        cursor = _TabixStreamCursor("Pf3D7_01_v3", 1000, 10, iter([]))
        self.assertTrue(reader._would_reuse_cursor([15], cursor))
        self.assertFalse(reader._would_reuse_cursor([350], cursor))  # >250 rows ahead
        self.assertFalse(reader._would_reuse_cursor([400], cursor))  # chrom change
        self.assertFalse(reader._would_reuse_cursor([15], None))     # no cursor

        reader._hydrate_debounce_s = 0.03
        reader._hydrate_max_wait_s = 0.06
        reader._hydrate_seek_debounce_s = 0.09
        reader._hydrate_seek_max_wait_s = 0.40

        class _V:
            FORMAT = ["GT"]
            INFO = {}
            genotypes = [[0, 1, False]]

            def __init__(self, pos, ref="A", alt=None):
                self.POS = pos
                self.REF = ref
                self.ALT = alt if alt is not None else ["T"]

            def format(self, _tag):
                return None

        queried = []
        done = threading.Event()

        class _FakeVcf:
            def __init__(self, _path):
                pass

            def __call__(self, region):
                queried.append(region)
                chrom, bounds = region.split(":")
                lo = int(bounds.split("-")[0])
                if chrom == "Pf3D7_02_v3":
                    done.set()
                return [_V(s.pos, s.ref, list(s.alt)) for s in sites if s.chrom == chrom and s.pos >= lo]

            def close(self):
                pass

        fake_cyvcf2 = mock.MagicMock()
        fake_cyvcf2.VCF.side_effect = _FakeVcf

        with mock.patch("vcfscape.core.vcf_reader.cyvcf2", fake_cyvcf2):
            reader._start_sample_hydration_worker()
            try:
                # Rapid non-reusable burst spaced 25ms apart (< 90ms seek debounce)
                # must collapse into ONE single seek after the pause.
                reader.request_sample_indices([0])
                time.sleep(0.025)
                reader.request_sample_indices([300])
                time.sleep(0.025)
                reader.request_sample_indices([400])
                self.assertTrue(done.wait(timeout=1.0))
            finally:
                reader._stop_workers = True
                reader._stop_event.set()
                with reader._sample_cond:
                    reader._sample_cond.notify_all()
                reader._sample_thread.join(timeout=1.0)

        self.assertEqual(queried, ["Pf3D7_02_v3:100"])

    def test_streaming_cursor_reseeks_on_dense_row_skip_and_circuit_breaker(self):
        from vcfscape.core.indexer import RecordLruCache
        from vcfscape.core.vcf_reader import _MinimalSite, _TabixStreamCursor

        # 600 ultra-dense sites only 5 bp apart (total span 3000 bp < 10kb bp cap!)
        dense_sites = [
            _MinimalSite("Pf3D7_01_v3", 1000 + i * 5, f"d{i}", "A", ("T",), 50.0, "PASS")
            for i in range(600)
        ]

        class _V:
            FORMAT = ["GT"]
            INFO = {}
            genotypes = [[0, 1, False]]

            def __init__(self, pos):
                self.POS = pos
                self.REF = "A"
                self.ALT = ["T"]

            def format(self, _tag):
                return None

        queries = []

        class _DenseVcf:
            def __call__(self, region):
                queries.append(region)
                chrom, bounds = region.split(":")
                lo = int(bounds.split("-")[0])
                return iter([_V(s.pos) for s in dense_sites if s.chrom == chrom and s.pos >= lo])

        reader = self._make_stub_reader(dense_sites, ["S0"])
        reader._sample_cache = RecordLruCache(maxsize=2500)
        reader.set_visible_rows(10)
        vcf = _DenseVcf()
        cursor_state = [None]

        # Hydrate row 0 (+ prefetch 1..200 -> cursor.last_row_idx == 200)
        self.assertEqual(reader._hydrate_indices_tabix([0], tabix_vcf=vcf, cursor_state=cursor_state), [0])
        self.assertEqual(queries, ["Pf3D7_01_v3:1000"])

        # Jump forward to row 550 (row_gap=350 > 250 even though bp gap is only 1750 < 10000!)
        # Must re-seek directly instead of linearly scanning 350 skipped rows.
        self.assertEqual(reader._hydrate_indices_tabix([550], tabix_vcf=vcf, cursor_state=cursor_state), [550])
        self.assertEqual(len(queries), 2)
        self.assertEqual(queries[-1], "Pf3D7_01_v3:3750")

        # Live circuit breaker: if a reused cursor unexpectedly encounters >=250 records < min_pos,
        # it drops the cursor and opens a direct seek instead of chewing through thousands of bystanders.
        cb_queries = []

        class _CircuitBreakerVcf:
            def __call__(self, region):
                cb_queries.append(region)
                chrom, bounds = region.split(":")
                lo = int(bounds.split("-")[0])
                return iter([_V(s.pos) for s in dense_sites if s.chrom == chrom and s.pos >= lo])

        stale_iter = iter([_V(1000 + i * 2) for i in range(400)])
        cb_state = [_TabixStreamCursor("Pf3D7_01_v3", 1000, 500, stale_iter)]
        reader._sample_cache.clear()
        self.assertEqual(reader._hydrate_indices_tabix([550], tabix_vcf=_CircuitBreakerVcf(), cursor_state=cb_state), [550])
        self.assertEqual(cb_queries, ["Pf3D7_01_v3:3750"])


if __name__ == "__main__":
    unittest.main()



