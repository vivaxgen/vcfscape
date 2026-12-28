"""
High-performance Mandatory cyvcf2 Dual-Handle VCF Reader with Pre-Open Index Guard:
1. Enforces a pre-open >100 MB unindexed file check (.tbi / .csi) before opening any handle.
2. Requires cyvcf2 for all VCF/VCF.GZ/BCF parsing (no pure-Python fallback parsers).
3. Handle 1 (Site Reader): Opens cyvcf2.VCF(path, samples=[]) to stream minimal core
   variant fields (CHROM, POS, ID, REF, ALT, QUAL, FILTER) without allocating per-row
   INFO dicts, FORMAT lists, or sample genotypes across background rows.
4. Handle 2 (Viewport Sample Reader): Hydrates requested viewport windows on demand into a
   thread-safe RecordLruCache using Tabix/CSI region queries or bounded cyvcf2 scan.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping
import os
import sys
import time
import threading
from typing import Iterator, List, Dict, Any, Optional, Tuple, Callable, Sequence, Set

from vcfscape.core.malaria_db import MalariaAnnotationDB, MarkerAnnotation
from vcfscape.core.indexer import RecordLruCache

try:
    import cyvcf2
    _CYVCF2_IMPORT_ERROR: Optional[BaseException] = None
except ImportError as exc:
    cyvcf2 = None  # type: ignore
    _CYVCF2_IMPORT_ERROR = exc

LARGE_UNINDEXED_THRESHOLD_BYTES = 100 * 1024 * 1024  # 100 MB
_TABIX_CLUSTER_GAP = 10_000
_TABIX_CLUSTER_SPAN = 50_000
_TABIX_MIN_PREFETCH = 200
_TABIX_CURSOR_MAX_SKIP = 10_000
_TABIX_CURSOR_MAX_SKIP_RECORDS = 250


class _TabixStreamCursor:
    """Single-threaded forward-streaming Tabix iterator avoiding repeated bin-start seeks."""

    __slots__ = ("chrom", "last_pos", "last_row_idx", "it", "pending_v", "pending_pos", "exhausted")

    def __init__(self, chrom: str, start_pos: int, start_row_idx: int, it: Iterator[Any]):
        self.chrom = chrom
        self.last_pos = start_pos
        self.last_row_idx = start_row_idx
        self.it = it
        self.pending_v: Any = None
        self.pending_pos: int = -1
        self.exhausted = False


class _TabixTracer:
    """Opt-in Tabix timing and cache-hit logger controlled by VCFSCAPE_TABIX_TRACE."""

    def __init__(self, stream: Any, owns_stream: bool):
        self._stream = stream
        self._owns_stream = owns_stream
        self._lock = threading.Lock()
        self._finished = False
        self.calls = 0
        self.total_ms = 0.0
        self.requested_rows = 0
        self.requested_hydrated = 0
        self.prefetched_rows = 0
        self.bystanders_skipped = 0
        self.cancelled_calls = 0
        self.cursor_reuses = 0
        self.cache_hits = 0
        self.cache_misses = 0

    def record_request(self, hits: int, misses: int) -> None:
        with self._lock:
            self.cache_hits += hits
            self.cache_misses += misses

    def record_call(
        self,
        *,
        regions: int,
        elapsed_ms: float,
        req_count: int,
        req_hydrated: int,
        prefetched: int,
        bystanders: int,
        cancelled: bool,
        direction: int,
        reused: int = 0,
    ) -> None:
        with self._lock:
            if self._finished:
                return
            self.calls += 1
            self.total_ms += elapsed_ms
            self.requested_rows += req_count
            self.requested_hydrated += req_hydrated
            self.prefetched_rows += prefetched
            self.bystanders_skipped += bystanders
            self.cursor_reuses += reused
            if cancelled:
                self.cancelled_calls += 1
            line = (
                f"[tabix] call={self.calls} ms={elapsed_ms:.2f} regions={regions} "
                f"reused={reused} req={req_hydrated}/{req_count} prefetch={prefetched} "
                f"bystanders={bystanders} cancelled={int(cancelled)} "
                f"dir={'+1' if direction >= 0 else '-1'}\n"
            )
            try:
                self._stream.write(line)
                self._stream.flush()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            if self._finished:
                return
            self._finished = True
            avg_ms = (self.total_ms / self.calls) if self.calls else 0.0
            summary = (
                f"[tabix-summary] calls={self.calls} total_ms={self.total_ms:.2f} "
                f"avg_ms={avg_ms:.2f} cursor_reuses={self.cursor_reuses} "
                f"req={self.requested_hydrated}/{self.requested_rows} "
                f"prefetch={self.prefetched_rows} bystanders={self.bystanders_skipped} "
                f"cancelled={self.cancelled_calls} cache_hits={self.cache_hits} "
                f"cache_misses={self.cache_misses}\n"
            )
            try:
                self._stream.write(summary)
                self._stream.flush()
            except Exception:
                pass
            if self._owns_stream:
                try:
                    self._stream.close()
                except Exception:
                    pass


def _create_tabix_tracer() -> Optional[_TabixTracer]:
    raw = os.environ.get("VCFSCAPE_TABIX_TRACE", "").strip()
    lower = raw.lower()
    if not raw or lower in ("0", "false", "no"):
        return None
    if lower in ("1", "true", "yes", "stderr"):
        return _TabixTracer(sys.stderr, owns_stream=False)
    try:
        parent = os.path.dirname(os.path.abspath(raw))
        if parent:
            os.makedirs(parent, exist_ok=True)
        fh = open(raw, "a", encoding="utf-8", buffering=1)
        return _TabixTracer(fh, owns_stream=True)
    except Exception:
        return None


class UnindexedLargeVcfError(Exception):
    """Raised before opening a VCF file when size > 100 MB and no .tbi/.csi index is available."""

    def __init__(self, filepath: str, file_size_bytes: int, suggested_command: str):
        self.filepath = os.path.abspath(filepath)
        self.file_size_bytes = file_size_bytes
        self.suggested_command = suggested_command
        size_mb = file_size_bytes / (1024 * 1024)
        super().__init__(
            f"VCF file '{os.path.basename(self.filepath)}' is {size_mb:.1f} MB (> 100 MB) and has no index.\n"
            f"Opening large unindexed VCF files is disabled to prevent UI stalls.\n"
            f"Please build an index first, e.g.:\n  {suggested_command}"
        )


def has_vcf_index(filepath: str) -> bool:
    """Check if a Tabix (.tbi) or CSI (.csi) index exists via filesystem checks only."""
    abs_path = os.path.abspath(filepath)
    return os.path.exists(f"{abs_path}.tbi") or os.path.exists(f"{abs_path}.csi")


def check_vcf_index_requirement(
    filepath: str,
    max_unindexed_bytes: int = LARGE_UNINDEXED_THRESHOLD_BYTES,
) -> None:
    """Enforce index requirement for VCF/BCF files larger than 100 MB before opening the file."""
    abs_path = os.path.abspath(filepath)
    if not os.path.exists(abs_path):
        return
    file_size = os.path.getsize(abs_path)
    if file_size > max_unindexed_bytes and not has_vcf_index(abs_path):
        lower = abs_path.lower()
        if lower.endswith(".bcf"):
            cmd = f'bcftools index "{abs_path}"'
        elif lower.endswith(".gz") or lower.endswith(".bgz"):
            cmd = f'tabix -p vcf "{abs_path}"  # or: bcftools index "{abs_path}"'
        else:
            cmd = f'bgzip -c "{abs_path}" > "{abs_path}.gz" && tabix -p vcf "{abs_path}.gz"'
        raise UnindexedLargeVcfError(abs_path, file_size, cmd)


class _MinimalSite:
    """Ultra-lightweight core site tuple stored by Handle 1 without INFO/FORMAT/annotation dicts."""
    __slots__ = (
        "chrom", "pos", "var_id", "ref", "alt", "qual", "filter",
        "is_multiallelic", "is_indel",
    )

    def __init__(
        self,
        chrom: str,
        pos: int,
        var_id: str,
        ref: str,
        alt: Tuple[str, ...],
        qual: Optional[float],
        filter_str: str,
    ):
        self.chrom = chrom
        self.pos = pos
        self.var_id = var_id or "."
        self.ref = ref
        self.alt = alt
        self.qual = qual
        self.filter = filter_str or "PASS"
        self.is_multiallelic = len(alt) > 1
        self.is_indel = len(ref) != 1 or any(len(a) != 1 for a in alt)

    @property
    def alt_str(self) -> str:
        return ",".join(self.alt)

    def to_variant_record(
        self,
        info: Optional[Dict[str, Any]] = None,
        format_keys: Optional[List[str]] = None,
    ) -> "VariantRecord":
        return VariantRecord(
            chrom=self.chrom,
            pos=self.pos,
            var_id=self.var_id,
            ref=self.ref,
            alt=list(self.alt),
            qual=self.qual,
            filter_str=self.filter,
            info=info if info is not None else {},
            format_keys=format_keys if format_keys is not None else ["GT"],
            sample_data={},
            genotypes={},
            depths={},
            ad={},
            samples_loaded=False,
        )


def extract_minimal_site_columns(
    records: Sequence[_MinimalSite],
) -> Tuple[List[Any], ...]:
    """Extract parallel FixedArrowBuffer column lists from _MinimalSite records.

    Pure read-only with respect to MalariaAnnotationDB so Handle 1 can run this
    safely off the UI thread and hand ready-to-extend batches to FixedArrowBuffer.
    """
    b_chrom: List[Any] = []
    b_pos: List[int] = []
    b_id: List[Any] = []
    b_ref: List[Any] = []
    b_alt: List[str] = []
    b_qual: List[str] = []
    b_filter: List[Any] = []
    b_info: List[str] = []
    b_format: List[str] = []
    b_gene: List[str] = []
    batch_qual: List[Optional[float]] = []
    batch_indel: List[bool] = []
    batch_multi: List[bool] = []
    batch_drug: List[bool] = []

    lookup = MalariaAnnotationDB.lookup
    a_chrom = b_chrom.append
    a_pos = b_pos.append
    a_id = b_id.append
    a_ref = b_ref.append
    a_alt = b_alt.append
    a_qual = b_qual.append
    a_filter = b_filter.append
    a_info = b_info.append
    a_format = b_format.append
    a_gene = b_gene.append
    a_qval = batch_qual.append
    a_indel = batch_indel.append
    a_multi = batch_multi.append
    a_drug = batch_drug.append

    for r in records:
        qual_val = r.qual
        qual_str = f"{qual_val:.0f}" if qual_val is not None else "."
        r_alt = r.alt
        alt_str = ",".join(r_alt) if r_alt else "."
        ann = lookup(r.chrom, r.pos, r.ref, alt_str)

        a_chrom(r.chrom)
        a_pos(int(r.pos))
        a_id(r.var_id or ".")
        a_ref(r.ref)
        a_alt(alt_str)
        a_qual(qual_str)
        a_filter(r.filter)
        a_info(".")
        a_format("GT")
        a_gene(ann.gene if ann is not None else ".")

        a_qval(qual_val)
        a_indel(bool(r.is_indel))
        a_multi(bool(r.is_multiallelic))
        a_drug(ann is not None)

    return (
        b_chrom,
        b_pos,
        b_id,
        b_ref,
        b_alt,
        b_qual,
        b_filter,
        b_info,
        b_format,
        b_gene,
        batch_qual,
        batch_indel,
        batch_multi,
        batch_drug,
    )


class VariantRecord:
    """Normalized internal representation of a VCF variant row."""
    __slots__ = (
        "chrom", "pos", "var_id", "ref", "alt", "qual", "filter", "info",
        "format_keys", "sample_data", "genotypes", "depths", "ad",
        "is_multiallelic", "is_indel", "var_type", "drug_annotation",
        "gene", "impact", "mutation", "drug", "samples_loaded"
    )

    def __init__(
        self,
        chrom: str,
        pos: int,
        var_id: str,
        ref: str,
        alt: List[str],
        qual: Optional[float],
        filter_str: str,
        info: Dict[str, Any],
        format_keys: List[str],
        sample_data: Dict[str, Dict[str, Any]],
        genotypes: Dict[str, Tuple[int, ...]],
        depths: Dict[str, int],
        ad: Dict[str, List[int]],
        samples_loaded: bool = True,
    ):
        self.chrom = chrom
        self.pos = pos
        self.var_id = var_id or "."
        self.ref = ref
        self.alt = alt
        self.qual = qual
        self.filter = filter_str
        self.info = info
        self.format_keys = format_keys
        self.sample_data = sample_data
        self.genotypes = genotypes
        self.depths = depths
        self.ad = ad
        self.samples_loaded = samples_loaded

        self.is_multiallelic = len(self.alt) > 1
        self.is_indel = len(self.ref) != 1 or any(len(a) != 1 for a in self.alt)

        if self.is_multiallelic and self.is_indel:
            self.var_type = "Multi-Allelic INDEL"
        elif self.is_multiallelic:
            self.var_type = "Multi-Allelic SNP"
        elif self.is_indel:
            self.var_type = "INDEL"
        else:
            self.var_type = "SNP"

        self.drug_annotation: Optional[MarkerAnnotation] = MalariaAnnotationDB.lookup(
            self.chrom, self.pos, self.ref, ",".join(self.alt)
        )

        self.gene = str(self.info.get("GENE", (self.drug_annotation.gene if self.drug_annotation else ".")))
        self.impact = str(self.info.get("IMPACT", (self.drug_annotation.impact if self.drug_annotation else ".")))
        self.mutation = str(self.info.get("MUT", (self.drug_annotation.mutation if self.drug_annotation else ".")))
        self.drug = str(self.info.get("DRUG", (self.drug_annotation.drug if self.drug_annotation else ".")))

    def with_samples(self, payload: Dict[str, Any]) -> "VariantRecord":
        """Return a VariantRecord copy sharing site metadata with attached hydrated sample payload."""
        rec = VariantRecord.__new__(VariantRecord)
        rec.chrom = self.chrom
        rec.pos = self.pos
        rec.var_id = self.var_id
        rec.ref = self.ref
        rec.alt = self.alt
        rec.qual = self.qual
        rec.filter = self.filter
        info = payload.get("info")
        rec.info = info if info is not None else self.info
        rec.is_multiallelic = self.is_multiallelic
        rec.is_indel = self.is_indel
        rec.var_type = self.var_type
        rec.drug_annotation = self.drug_annotation
        rec.gene = str(rec.info.get("GENE", (rec.drug_annotation.gene if rec.drug_annotation else ".")))
        rec.impact = str(rec.info.get("IMPACT", (rec.drug_annotation.impact if rec.drug_annotation else ".")))
        rec.mutation = str(rec.info.get("MUT", (rec.drug_annotation.mutation if rec.drug_annotation else ".")))
        rec.drug = str(rec.info.get("DRUG", (rec.drug_annotation.drug if rec.drug_annotation else ".")))

        rec.format_keys = payload.get("format_keys", self.format_keys)
        rec.sample_data = payload["sample_data"]
        rec.genotypes = payload["genotypes"]
        rec.depths = payload["depths"]
        rec.ad = payload["ad"]
        rec.samples_loaded = True
        return rec

    @property
    def alt_str(self) -> str:
        return ",".join(self.alt)

    @property
    def num_alleles(self) -> int:
        return 1 + len(self.alt)


def _minimal_site_from_cyvcf2(v: Any) -> _MinimalSite:
    """Minimal cyvcf2 extractor reading ONLY core fixed fields (skips INFO, FORMAT, genotypes)."""
    alts = tuple(v.ALT) if v.ALT else ()
    return _MinimalSite(
        chrom=v.CHROM,
        pos=int(v.POS),
        var_id=v.ID or ".",
        ref=v.REF,
        alt=alts,
        qual=float(v.QUAL) if v.QUAL is not None else None,
        filter_str=v.FILTER or "PASS",
    )


def _site_record_from_cyvcf2(v: Any) -> VariantRecord:
    """Create full site VariantRecord (with INFO/FORMAT) for initial visible slice or eager queries."""
    alts = list(v.ALT) if v.ALT else []
    try:
        info_dict = dict(v.INFO) if v.INFO else {}
    except Exception:
        info_dict = {}
    v_format_keys = list(v.FORMAT) if v.FORMAT else ["GT"]

    return VariantRecord(
        chrom=v.CHROM,
        pos=int(v.POS),
        var_id=v.ID or ".",
        ref=v.REF,
        alt=alts,
        qual=float(v.QUAL) if v.QUAL is not None else None,
        filter_str=v.FILTER or "PASS",
        info=info_dict,
        format_keys=v_format_keys,
        sample_data={},
        genotypes={},
        depths={},
        ad={},
        samples_loaded=False,
    )


def _decode_gt_entry(raw_gt: Any) -> Tuple[Tuple[int, ...], str]:
    """Decode one sample's genotype row (cyvcf2 numpy row or Python list) into (tuple, str)."""
    gt_len_raw = len(raw_gt)
    if gt_len_raw == 0:
        return ((-1,), ".")
    if gt_len_raw == 1:
        g0 = int(raw_gt[0])
        return ((g0,), str(g0) if g0 >= 0 else ".")

    phase = raw_gt[-1]
    sep = "|" if (phase is True or phase == 1) else "/"
    alleles = raw_gt[:-1]
    a_len = len(alleles)
    if a_len == 2:
        g0 = int(alleles[0])
        g1 = int(alleles[1])
        if g1 == -2:
            # cyvcf2 vector-end padding for haploid sample in a mixed-ploidy site
            return ((g0,), str(g0) if g0 >= 0 else ".")
        s0 = str(g0) if g0 >= 0 else "."
        s1 = str(g1) if g1 >= 0 else "."
        return ((g0, g1), f"{s0}{sep}{s1}")
    if a_len == 1:
        g0 = int(alleles[0])
        return ((g0,), str(g0) if g0 >= 0 else ".")
    if a_len == 0:
        return ((-1,), ".")

    gt_list: List[int] = []
    gt_parts: List[str] = []
    for g in alleles:
        gi = int(g)
        if gi == -2:
            continue
        gt_list.append(gi)
        gt_parts.append(str(gi) if gi >= 0 else ".")
    if not gt_list:
        return ((-1,), ".")
    return (tuple(gt_list), sep.join(gt_parts))


def _detach_format_1d(arr: Any) -> Tuple[Any, int]:
    """Keep a 1D indexable buffer (numpy view preferred, else .tolist()) and its length."""
    if arr is None:
        return (None, 0)
    reshaped = arr.reshape(-1)
    if hasattr(reshaped, "shape") and hasattr(reshaped, "__getitem__"):
        return (reshaped, int(reshaped.shape[0]))
    data = reshaped.tolist()
    return (data, len(data) if data is not None else 0)


def _detach_format_2d(arr: Any) -> Tuple[Any, int]:
    """Keep a 2D indexable buffer (numpy array preferred, else .tolist()) and its row count."""
    if arr is None:
        return (None, 0)
    if hasattr(arr, "shape") and hasattr(arr, "__getitem__"):
        return (arr, int(arr.shape[0]))
    data = arr.tolist()
    return (data, len(data) if data is not None else 0)


class _LazySamplePayload:
    """Compact detached raw sample arrays decoded lazily per sample and tag."""

    __slots__ = (
        "samples",
        "sample_index",
        "gt_data",
        "gt_len",
        "dp_data",
        "dp_len",
        "gq_data",
        "gq_len",
        "ad_data",
        "ad_len",
        "_gt_cache",
        "_dp_cache",
        "_ad_cache",
        "_sd_cache",
    )

    def __init__(
        self,
        samples: List[str],
        sample_index: Dict[str, int],
        gt_data: Any,
        gt_len: int,
        dp_data: Any,
        dp_len: int,
        gq_data: Any,
        gq_len: int,
        ad_data: Any,
        ad_len: int,
    ):
        self.samples = samples
        self.sample_index = sample_index
        self.gt_data = gt_data
        self.gt_len = gt_len
        self.dp_data = dp_data
        self.dp_len = dp_len
        self.gq_data = gq_data
        self.gq_len = gq_len
        self.ad_data = ad_data
        self.ad_len = ad_len
        self._gt_cache: Dict[int, Tuple[Tuple[int, ...], str]] = {}
        self._dp_cache: Dict[int, int] = {}
        self._ad_cache: Dict[int, Tuple[List[int], str]] = {}
        self._sd_cache: Dict[str, Dict[str, Any]] = {}

    def decode_gt(self, idx: int) -> Tuple[Tuple[int, ...], str]:
        cached = self._gt_cache.get(idx)
        if cached is not None:
            return cached
        if self.gt_data is not None and idx < self.gt_len:
            res = _decode_gt_entry(self.gt_data[idx])
        else:
            res = ((-1,), "./.")
        self._gt_cache[idx] = res
        return res

    def decode_dp_raw(self, idx: int) -> int:
        cached = self._dp_cache.get(idx)
        if cached is not None:
            return cached
        raw_dp = int(self.dp_data[idx]) if (self.dp_data is not None and idx < self.dp_len) else -1
        self._dp_cache[idx] = raw_dp
        return raw_dp

    def decode_gq_display(self, idx: int) -> Any:
        raw_gq = int(self.gq_data[idx]) if (self.gq_data is not None and idx < self.gq_len) else -1
        return raw_gq if raw_gq >= 0 else "."

    def decode_ad(self, idx: int) -> Tuple[List[int], str]:
        cached = self._ad_cache.get(idx)
        if cached is not None:
            return cached
        if self.ad_data is not None and idx < self.ad_len:
            ad_vals: List[int] = []
            ad_parts: List[str] = []
            for x in self.ad_data[idx]:
                if x >= 0:
                    xi = int(x)
                    ad_vals.append(xi)
                    ad_parts.append(str(xi))
            res = (ad_vals, ",".join(ad_parts) if ad_parts else ".")
        else:
            res = ([], ".")
        self._ad_cache[idx] = res
        return res

    def decode_sample_dict(self, sample_id: str, idx: int) -> Dict[str, Any]:
        cached = self._sd_cache.get(sample_id)
        if cached is not None:
            return cached
        _, gt_str = self.decode_gt(idx)
        raw_dp = self.decode_dp_raw(idx)
        gq_display = self.decode_gq_display(idx)
        _, ad_str = self.decode_ad(idx)
        entry = {
            "GT": gt_str,
            "DP": raw_dp if raw_dp >= 0 else ".",
            "AD": ad_str,
            "GQ": gq_display,
        }
        self._sd_cache[sample_id] = entry
        return entry


class _LazySampleDataMap(Mapping):
    """Read-only dict-compatible view over per-sample {GT, DP, AD, GQ} dicts."""

    __slots__ = ("_payload",)

    def __init__(self, payload: _LazySamplePayload):
        self._payload = payload

    def __getitem__(self, sample_id: str) -> Dict[str, Any]:
        idx = self._payload.sample_index[sample_id]
        return self._payload.decode_sample_dict(sample_id, idx)

    def get(self, sample_id: str, default: Any = None) -> Any:
        idx = self._payload.sample_index.get(sample_id)
        if idx is None:
            return default
        return self._payload.decode_sample_dict(sample_id, idx)

    def __contains__(self, sample_id: object) -> bool:
        return sample_id in self._payload.sample_index

    def __len__(self) -> int:
        return len(self._payload.sample_index)

    def __iter__(self) -> Iterator[str]:
        return iter(self._payload.sample_index)


class _LazyGenotypesMap(Mapping):
    """Read-only dict-compatible view over per-sample genotype allele tuples."""

    __slots__ = ("_payload",)

    def __init__(self, payload: _LazySamplePayload):
        self._payload = payload

    def __getitem__(self, sample_id: str) -> Tuple[int, ...]:
        idx = self._payload.sample_index[sample_id]
        return self._payload.decode_gt(idx)[0]

    def get(self, sample_id: str, default: Any = None) -> Any:
        idx = self._payload.sample_index.get(sample_id)
        if idx is None:
            return default
        return self._payload.decode_gt(idx)[0]

    def __contains__(self, sample_id: object) -> bool:
        return sample_id in self._payload.sample_index

    def __len__(self) -> int:
        return len(self._payload.sample_index)

    def __iter__(self) -> Iterator[str]:
        return iter(self._payload.sample_index)


class _LazyDepthsMap(Mapping):
    """Read-only dict-compatible view over per-sample integer depth values."""

    __slots__ = ("_payload",)

    def __init__(self, payload: _LazySamplePayload):
        self._payload = payload

    def __getitem__(self, sample_id: str) -> int:
        idx = self._payload.sample_index[sample_id]
        raw_dp = self._payload.decode_dp_raw(idx)
        return raw_dp if raw_dp >= 0 else 0

    def get(self, sample_id: str, default: Any = None) -> Any:
        idx = self._payload.sample_index.get(sample_id)
        if idx is None:
            return default
        raw_dp = self._payload.decode_dp_raw(idx)
        return raw_dp if raw_dp >= 0 else 0

    def __contains__(self, sample_id: object) -> bool:
        return sample_id in self._payload.sample_index

    def __len__(self) -> int:
        return len(self._payload.sample_index)

    def __iter__(self) -> Iterator[str]:
        return iter(self._payload.sample_index)


class _LazyADMap(Mapping):
    """Read-only dict-compatible view over per-sample allelic depth lists."""

    __slots__ = ("_payload",)

    def __init__(self, payload: _LazySamplePayload):
        self._payload = payload

    def __getitem__(self, sample_id: str) -> List[int]:
        idx = self._payload.sample_index[sample_id]
        return self._payload.decode_ad(idx)[0]

    def get(self, sample_id: str, default: Any = None) -> Any:
        idx = self._payload.sample_index.get(sample_id)
        if idx is None:
            return default
        return self._payload.decode_ad(idx)[0]

    def __contains__(self, sample_id: object) -> bool:
        return sample_id in self._payload.sample_index

    def __len__(self) -> int:
        return len(self._payload.sample_index)

    def __iter__(self) -> Iterator[str]:
        return iter(self._payload.sample_index)


def _sample_payload_from_cyvcf2(
    v: Any,
    samples: List[str],
    sample_index: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """Capture detached raw sample arrays from a cyvcf2 variant for lazy per-sample decoding."""
    v_format_keys = list(v.FORMAT) if v.FORMAT else ["GT"]
    try:
        info_dict = dict(v.INFO) if v.INFO else {}
    except Exception:
        info_dict = {}

    if not samples:
        return {
            "info": info_dict,
            "format_keys": v_format_keys,
            "sample_data": {},
            "genotypes": {},
            "depths": {},
            "ad": {},
        }

    gt_data: Any = None
    gt_len = 0
    has_gt = "GT" in v_format_keys
    # Prefer cyvcf2's C-backed genotype.array() when available; fall back to v.genotypes.
    gt_obj = getattr(v, "genotype", None)
    gt_arr_fn = getattr(gt_obj, "array", None) if gt_obj is not None else None
    if callable(gt_arr_fn):
        try:
            gt_arr = gt_arr_fn()
            if gt_arr is not None:
                gt_data = gt_arr
                gt_len = int(gt_arr.shape[0]) if hasattr(gt_arr, "shape") else len(gt_arr)
        except Exception:
            gt_data = None
            gt_len = 0
    if gt_data is None:
        v_gt = v.genotypes if (has_gt or getattr(v, "genotypes", None) is not None) else None
        if v_gt is not None:
            gt_data = v_gt
            gt_len = len(v_gt)

    dp_data, dp_len = _detach_format_1d(v.format("DP") if "DP" in v_format_keys else None)
    ad_data, ad_len = _detach_format_2d(v.format("AD") if "AD" in v_format_keys else None)
    gq_data, gq_len = _detach_format_1d(v.format("GQ") if "GQ" in v_format_keys else None)

    resolved_index = sample_index if sample_index is not None else {s: idx for idx, s in enumerate(samples)}
    lazy_payload = _LazySamplePayload(
        samples=samples,
        sample_index=resolved_index,
        gt_data=gt_data,
        gt_len=gt_len,
        dp_data=dp_data,
        dp_len=dp_len,
        gq_data=gq_data,
        gq_len=gq_len,
        ad_data=ad_data,
        ad_len=ad_len,
    )

    return {
        "info": info_dict,
        "format_keys": v_format_keys,
        "sample_data": _LazySampleDataMap(lazy_payload),
        "genotypes": _LazyGenotypesMap(lazy_payload),
        "depths": _LazyDepthsMap(lazy_payload),
        "ad": _LazyADMap(lazy_payload),
    }


def _full_record_from_cyvcf2(v: Any, samples: List[str]) -> VariantRecord:
    site = _site_record_from_cyvcf2(v)
    payload = _sample_payload_from_cyvcf2(v, samples)
    return site.with_samples(payload)


class VcfReader:
    """
    Mandatory Dual-Handle cyvcf2 VCF Reader:
    - Enforces >100 MB unindexed file check before opening any handle.
    - Handle 1 (`samples=[]`): Minimal core site stream (CHROM, POS, ID, REF, ALT, QUAL, FILTER).
    - Handle 2 (full samples): Viewport-only on-demand LRU sample hydration via Tabix/CSI or cyvcf2 scan.
    """

    def __init__(self, filepath: str, lazy: bool = True, allow_unindexed_large: bool = False):
        if cyvcf2 is None:
            raise RuntimeError(
                "cyvcf2 is mandatory for VCFscape. Install cyvcf2 and retry."
            ) from _CYVCF2_IMPORT_ERROR

        self.filepath = os.path.abspath(filepath)
        if not os.path.exists(self.filepath):
            raise FileNotFoundError(f"VCF file not found: {self.filepath}")

        if not allow_unindexed_large:
            check_vcf_index_requirement(self.filepath)

        lower = self.filepath.lower()
        self.is_gzipped = lower.endswith(".gz") or lower.endswith(".bgz")
        self.is_bcf = lower.endswith(".bcf")
        self.has_tabix = has_vcf_index(self.filepath)
        self.samples: List[str] = []
        self._sample_to_idx: Dict[str, int] = {}
        self.contigs: List[str] = []
        self.header_lines: List[str] = []
        self.backend = "cyvcf2_dual_tabix" if self.has_tabix else "cyvcf2_dual"

        self._sample_cache = RecordLruCache(maxsize=2500 if self.has_tabix else None)
        self._site_records: List[Any] = []  # VariantRecord for initial slice, _MinimalSite for rest
        self._site_col_batches: List[Tuple[int, int, Tuple[List[Any], ...]]] = []
        self._site_col_starts: List[int] = []
        self._materialized_sites: Dict[int, VariantRecord] = {}
        self._site_lock = threading.RLock()
        self._records: List[VariantRecord] = []

        self._total_variants_count: Optional[int] = None
        self._site_stream_done = False
        self._site_thread: Optional[threading.Thread] = None
        self._sample_thread: Optional[threading.Thread] = None
        self._sample_cond = threading.Condition()
        self._pending_indices: Optional[List[int]] = None
        self._priority_indices: Set[int] = set()
        self._priority_version: int = 0
        self._hydrate_debounce_s: float = 0.05
        self._hydrate_max_wait_s: float = 0.15
        self._hydrate_seek_debounce_s: float = 0.10
        self._hydrate_seek_max_wait_s: float = 0.50
        self._unindexed_pass_done = False
        self._focus_row: int = 0
        self._visible_rows: int = 40
        self._scroll_dir: int = 1
        self._last_req_anchor: Optional[int] = None
        self._tabix_tracer: Optional[_TabixTracer] = _create_tabix_tracer()
        self._stop_event = threading.Event()
        self._stop_workers = False

        self._count_callbacks: List[Callable[[int], None]] = []
        self._progress_callbacks: List[Callable[[int], None]] = []
        self._hydration_callbacks: List[Callable[[List[int]], None]] = []

        # 1. Fast Header Extraction via cyvcf2
        self._load_header_only()

        # 2. Start Minimal Handle 1 + Viewport-Only Handle 2
        self._start_dual_pipelines(lazy=lazy)

        # 3. Eagerly hydrate small datasets or when lazy=False
        if not lazy or (self._total_variants_count is not None and self._total_variants_count <= 500):
            self._preload_all_records()

    def _load_header_only(self) -> None:
        """Extract samples, contigs, and header metadata lines directly via cyvcf2."""
        self.samples.clear()
        self.contigs.clear()
        self.header_lines.clear()

        vcf_hdr = cyvcf2.VCF(self.filepath)
        try:
            raw_hdr = str(vcf_hdr.raw_header or "")
            for line in raw_hdr.splitlines():
                line = line.rstrip("\r\n")
                if not line:
                    continue
                self.header_lines.append(line)
                if line.startswith("##contig=<ID="):
                    cid = line.split("##contig=<ID=")[1].split(",")[0].split(">")[0]
                    self.contigs.append(cid)
            self.samples = list(vcf_hdr.samples)
            self._sample_to_idx = {s: idx for idx, s in enumerate(self.samples)}
        finally:
            try:
                vcf_hdr.close()
            except Exception:
                pass

    def _emit_progress(self, count: int) -> None:
        if self._stop_workers or self._stop_event.is_set():
            return
        for pcb in list(self._progress_callbacks):
            if self._stop_workers or self._stop_event.is_set():
                return
            try:
                pcb(count)
            except Exception:
                pass

    def _emit_count_complete(self, total: int) -> None:
        if self._stop_workers or self._stop_event.is_set():
            return
        for cb in list(self._count_callbacks):
            if self._stop_workers or self._stop_event.is_set():
                return
            try:
                cb(total)
            except Exception:
                pass

    def _emit_hydration(self, indices: List[int]) -> None:
        if not indices or self._stop_workers or self._stop_event.is_set():
            return
        for hcb in list(self._hydration_callbacks):
            if self._stop_workers or self._stop_event.is_set():
                return
            try:
                hcb(indices)
            except Exception:
                pass

    def _materialize_site(self, row_idx: int, raw_site: Any) -> VariantRecord:
        """Convert _MinimalSite to VariantRecord on demand with bounded cache."""
        if isinstance(raw_site, VariantRecord):
            return raw_site
        cached = self._materialized_sites.get(row_idx)
        if cached is not None:
            return cached
        rec = raw_site.to_variant_record()
        if len(self._materialized_sites) > 2500:
            self._materialized_sites.clear()
        self._materialized_sites[row_idx] = rec
        return rec

    def _start_dual_pipelines(self, lazy: bool = True) -> None:
        """
        Launch Handle 1 (samples=[]) minimal site stream and Handle 2 viewport-only hydrator.
        Reads first 150 rows synchronously so FixedVariantTable renders immediately.
        """
        initial_batch = 150
        site_vcf = cyvcf2.VCF(self.filepath, samples=[])
        keep_open_for_worker = False
        try:
            for v in site_vcf:
                self._site_records.append(_site_record_from_cyvcf2(v))
                if len(self._site_records) >= initial_batch:
                    break

            if len(self._site_records) < initial_batch:
                self._site_stream_done = True
                self._total_variants_count = len(self._site_records)
                self._emit_progress(self._total_variants_count)
                self._emit_count_complete(self._total_variants_count)
            elif lazy:
                keep_open_for_worker = True
                self._start_cyvcf2_site_worker(site_vcf)
            else:
                for v in site_vcf:
                    self._site_records.append(_minimal_site_from_cyvcf2(v))
                self._site_stream_done = True
                self._total_variants_count = len(self._site_records)
                self._emit_progress(self._total_variants_count)
                self._emit_count_complete(self._total_variants_count)
        finally:
            if not keep_open_for_worker:
                try:
                    site_vcf.close()
                except Exception:
                    pass

        small_preloaded = (
            self._total_variants_count is not None and self._total_variants_count <= 500
        )
        if lazy and self.samples and not small_preloaded:
            self._start_sample_hydration_worker()

    def _start_cyvcf2_site_worker(self, site_vcf: Any) -> None:
        """Background Handle 1 worker extracting ONLY minimal core fields across remaining rows."""
        def _worker():
            try:
                batch: List[_MinimalSite] = []
                count = len(self._site_records)
                last_emit_t = time.monotonic()
                for v in site_vcf:
                    if self._stop_event.is_set() or self._stop_workers:
                        break
                    batch.append(_minimal_site_from_cyvcf2(v))
                    count += 1
                    if len(batch) >= 500:
                        col_tuple = extract_minimal_site_columns(batch)
                        batch_len = len(batch)
                        with self._site_lock:
                            start_row = len(self._site_records)
                            self._site_records.extend(batch)
                            self._site_col_batches.append((start_row, batch_len, col_tuple))
                            self._site_col_starts.append(start_row)
                        batch.clear()
                        now = time.monotonic()
                        if count % 2000 == 0 and (now - last_emit_t) >= 0.08:
                            last_emit_t = now
                            self._emit_progress(count)
                        time.sleep(0.0001)
                if batch and not self._stop_event.is_set() and not self._stop_workers:
                    col_tuple = extract_minimal_site_columns(batch)
                    batch_len = len(batch)
                    with self._site_lock:
                        start_row = len(self._site_records)
                        self._site_records.extend(batch)
                        self._site_col_batches.append((start_row, batch_len, col_tuple))
                        self._site_col_starts.append(start_row)
                with self._site_lock:
                    self._site_stream_done = True
                    if not self._stop_event.is_set() and not self._stop_workers:
                        self._total_variants_count = len(self._site_records)
                if not self._stop_event.is_set() and not self._stop_workers and self._total_variants_count is not None:
                    self._emit_progress(self._total_variants_count)
                    self._emit_count_complete(self._total_variants_count)
            except Exception:
                with self._site_lock:
                    self._site_stream_done = True
            finally:
                try:
                    site_vcf.close()
                except Exception:
                    pass

        self._site_thread = threading.Thread(target=_worker, daemon=True)
        self._site_thread.start()

    def _compute_prefetch_limit(self) -> int:
        raw_limit = max(_TABIX_MIN_PREFETCH, 4 * max(1, int(getattr(self, "_visible_rows", 40))))
        cache_max = getattr(self._sample_cache, "maxsize", None)
        if cache_max is not None and cache_max > 0:
            return min(raw_limit, max(1, cache_max // 2))
        return raw_limit

    def _hydrate_indices_tabix(
        self,
        indices: Sequence[int],
        tabix_vcf: Any = None,
        cancel_version: Optional[int] = None,
        cursor_state: Optional[List[Optional[_TabixStreamCursor]]] = None,
    ) -> List[int]:
        """Hydrate exact global row indices via compact Tabix/CSI clusters with directional prefetch.

        Prefetched rows are stored silently in ``_sample_cache`` while only originally
        requested rows are returned so UI callbacks avoid redrawing off-screen rows.
        When ``cursor_state`` (a 1-element list holding ``Optional[_TabixStreamCursor]``)
        is supplied by the single-threaded Handle 2 worker, forward same-chromosome scans
        keep an open streaming iterator to avoid repeated Tabix bin-start re-seeks.
        """
        def _is_cancelled() -> bool:
            return (
                self._stop_event.is_set()
                or self._stop_workers
                or (cancel_version is not None and self._priority_version != cancel_version)
            )

        if not self.samples or not indices or _is_cancelled():
            return []

        scroll_dir = getattr(self, "_scroll_dir", 1)
        prefetch_limit = self._compute_prefetch_limit()
        tracer = getattr(self, "_tabix_tracer", None)

        with self._site_lock:
            n_sites = len(self._site_records)
            missing = sorted({
                int(i) for i in indices
                if 0 <= int(i) < n_sites and not self._sample_cache.contains(int(i))
            })
            if not missing:
                return []
            requested_set: Set[int] = set(missing)
            target_sites = [(i, self._site_records[i]) for i in missing]

            # Extend sequentially in scroll direction up to prefetch_limit, stopping at
            # chromosome boundaries, warm cache segments, >10 kb gaps, or >50 kb span.
            prefetch_sites: List[Tuple[int, Any]] = []
            if prefetch_limit > 0:
                if scroll_dir >= 0:
                    edge_idx = missing[-1]
                    anchor_rec = self._site_records[edge_idx]
                    anchor_chrom = anchor_rec.chrom
                    anchor_pos = anchor_rec.pos
                    prev_pos = anchor_pos
                    for idx in range(edge_idx + 1, n_sites):
                        if len(prefetch_sites) >= prefetch_limit:
                            break
                        if self._sample_cache.contains(idx):
                            break
                        srec = self._site_records[idx]
                        if srec.chrom != anchor_chrom:
                            break
                        if (
                            (srec.pos - prev_pos) > _TABIX_CLUSTER_GAP
                            or (srec.pos - anchor_pos) > _TABIX_CLUSTER_SPAN
                        ):
                            break
                        prefetch_sites.append((idx, srec))
                        prev_pos = srec.pos
                else:
                    edge_idx = missing[0]
                    anchor_rec = self._site_records[edge_idx]
                    anchor_chrom = anchor_rec.chrom
                    anchor_pos = anchor_rec.pos
                    prev_pos = anchor_pos
                    for idx in range(edge_idx - 1, -1, -1):
                        if len(prefetch_sites) >= prefetch_limit:
                            break
                        if self._sample_cache.contains(idx):
                            break
                        srec = self._site_records[idx]
                        if srec.chrom != anchor_chrom:
                            break
                        if (
                            (prev_pos - srec.pos) > _TABIX_CLUSTER_GAP
                            or (anchor_pos - srec.pos) > _TABIX_CLUSTER_SPAN
                        ):
                            break
                        prefetch_sites.append((idx, srec))
                        prev_pos = srec.pos

        hydrated: List[int] = []
        if not self.has_tabix:
            return hydrated

        all_targets = target_sites + prefetch_sites
        owns_handle = tabix_vcf is None
        use_cursor = cursor_state is not None and not owns_handle
        t_start = time.perf_counter() if tracer is not None else 0.0
        region_count = 0
        reused_count = 0
        prefetched_count = 0
        bystanders_skipped = 0
        cancelled = False

        try:
            if owns_handle:
                tabix_vcf = cyvcf2.VCF(self.filepath)
            by_chrom: Dict[str, List[Tuple[int, Any]]] = {}
            for i, srec in all_targets:
                by_chrom.setdefault(srec.chrom, []).append((i, srec))

            sample_index = self._sample_to_idx
            for chrom, items in by_chrom.items():
                if _is_cancelled():
                    cancelled = True
                    break
                items.sort(key=lambda pair: (pair[1].pos, pair[0]))

                # Split sparse filtered hits into tight Tabix windows (<= 10kb gap, <= 50kb span)
                clusters: List[List[Tuple[int, Any]]] = []
                cur_cluster: List[Tuple[int, Any]] = []
                for pair in items:
                    if not cur_cluster:
                        cur_cluster.append(pair)
                    else:
                        gap = pair[1].pos - cur_cluster[-1][1].pos
                        span = pair[1].pos - cur_cluster[0][1].pos
                        if gap <= _TABIX_CLUSTER_GAP and span <= _TABIX_CLUSTER_SPAN:
                            cur_cluster.append(pair)
                        else:
                            clusters.append(cur_cluster)
                            cur_cluster = [pair]
                if cur_cluster:
                    clusters.append(cur_cluster)

                for cluster in clusters:
                    if _is_cancelled():
                        cancelled = True
                        break
                    min_pos = cluster[0][1].pos
                    max_pos = cluster[-1][1].pos
                    cluster_min_row = min(i for i, _ in cluster)
                    pos_set: Set[int] = set()
                    lookup: Dict[Tuple[int, str, str], List[int]] = {}
                    for i, s in cluster:
                        pos_set.add(s.pos)
                        lookup.setdefault((s.pos, s.ref, s.alt_str), []).append(i)

                    region_count += 1
                    cursor: Optional[_TabixStreamCursor] = None
                    if use_cursor:
                        existing = cursor_state[0]  # type: ignore[index]
                        is_reused = False
                        if existing is not None and not existing.exhausted and existing.chrom == chrom:
                            cur_pos = existing.pending_pos if existing.pending_v is not None else existing.last_pos
                            row_gap = cluster_min_row - existing.last_row_idx
                            if (
                                min_pos >= cur_pos
                                and (min_pos - cur_pos) <= _TABIX_CURSOR_MAX_SKIP
                                and row_gap <= _TABIX_CURSOR_MAX_SKIP_RECORDS
                            ):
                                cursor = existing
                                is_reused = True
                                reused_count += 1
                        if cursor is None:
                            # Drop previous iterator before opening a new query on the same handle
                            cursor_state[0] = None  # type: ignore[index]
                            cursor = _TabixStreamCursor(
                                chrom, min_pos, cluster_min_row, iter(tabix_vcf(f"{chrom}:{min_pos}"))
                            )
                            cursor_state[0] = cursor  # type: ignore[index]

                        skipped_before_min = 0
                        while True:
                            if cursor.pending_v is not None:
                                v = cursor.pending_v
                                v_pos = cursor.pending_pos
                                cursor.pending_v = None
                                cursor.pending_pos = -1
                            else:
                                try:
                                    v = next(cursor.it)
                                except StopIteration:
                                    cursor.exhausted = True
                                    break
                                v_pos = int(v.POS)

                            if v_pos > max_pos:
                                # Keep this variant buffered so the next forward cluster resumes cleanly
                                cursor.pending_v = v
                                cursor.pending_pos = v_pos
                                break

                            if _is_cancelled():
                                cursor.pending_v = v
                                cursor.pending_pos = v_pos
                                cancelled = True
                                break

                            if v_pos > cursor.last_pos:
                                cursor.last_pos = v_pos

                            if v_pos < min_pos:
                                bystanders_skipped += 1
                                skipped_before_min += 1
                                if is_reused and skipped_before_min >= _TABIX_CURSOR_MAX_SKIP_RECORDS:
                                    # Hyper-dense region: bail out of linear skip and seek directly
                                    cursor_state[0] = None  # type: ignore[index]
                                    reused_count = max(0, reused_count - 1)
                                    cursor = _TabixStreamCursor(
                                        chrom, min_pos, cluster_min_row, iter(tabix_vcf(f"{chrom}:{min_pos}"))
                                    )
                                    cursor_state[0] = cursor  # type: ignore[index]
                                    is_reused = False
                                    skipped_before_min = 0
                                continue

                            if v_pos not in pos_set:
                                bystanders_skipped += 1
                                continue

                            v_alts = ",".join(v.ALT) if v.ALT else ""
                            row_targets = lookup.get((v_pos, v.REF, v_alts))
                            if row_targets is not None:
                                payload = _sample_payload_from_cyvcf2(v, self.samples, sample_index)
                                for row_i in row_targets:
                                    self._sample_cache.put(row_i, payload)
                                    if row_i > cursor.last_row_idx:
                                        cursor.last_row_idx = row_i
                                    if row_i in requested_set:
                                        hydrated.append(row_i)
                                    else:
                                        prefetched_count += 1
                            else:
                                bystanders_skipped += 1
                    else:
                        for v in tabix_vcf(f"{chrom}:{min_pos}-{max_pos}"):
                            if _is_cancelled():
                                cancelled = True
                                break
                            v_pos = int(v.POS)
                            if v_pos not in pos_set:
                                bystanders_skipped += 1
                                continue
                            v_alts = ",".join(v.ALT) if v.ALT else ""
                            row_targets = lookup.get((v_pos, v.REF, v_alts))
                            if row_targets is not None:
                                payload = _sample_payload_from_cyvcf2(v, self.samples, sample_index)
                                for row_i in row_targets:
                                    self._sample_cache.put(row_i, payload)
                                    if row_i in requested_set:
                                        hydrated.append(row_i)
                                    else:
                                        prefetched_count += 1
                            else:
                                bystanders_skipped += 1
        except Exception:
            if use_cursor:
                cursor_state[0] = None  # type: ignore[index]
            if not owns_handle:
                raise
        finally:
            if tracer is not None:
                tracer.record_call(
                    regions=region_count,
                    elapsed_ms=(time.perf_counter() - t_start) * 1000.0,
                    req_count=len(requested_set),
                    req_hydrated=len(hydrated),
                    prefetched=prefetched_count,
                    bystanders=bystanders_skipped,
                    cancelled=cancelled,
                    direction=scroll_dir,
                    reused=reused_count,
                )
            if owns_handle and tabix_vcf is not None:
                try:
                    tabix_vcf.close()
                except Exception:
                    pass
        return hydrated

    def _hydrate_window_sync(self, start_idx: int, count: int) -> List[int]:
        """Hydrate sample payloads for [start_idx, start_idx + count) via cyvcf2 Handle 2."""
        if not self.samples or count <= 0 or self._stop_event.is_set() or self._stop_workers:
            return []

        with self._site_lock:
            end_idx = min(len(self._site_records), start_idx + count)
            missing = [i for i in range(start_idx, end_idx) if not self._sample_cache.contains(i)]
            if not missing:
                return []

        if self.has_tabix:
            return self._hydrate_indices_tabix(missing)

        # Unindexed (<= 100 MB): bounded scan up to last missing index when called synchronously
        hydrated: List[int] = []
        last_i = missing[-1]
        needed_set = set(missing)
        vcf2 = None
        try:
            vcf2 = cyvcf2.VCF(self.filepath)
            for idx, v in enumerate(vcf2):
                if idx > last_i or self._stop_event.is_set() or self._stop_workers:
                    break
                if idx in needed_set and not self._sample_cache.contains(idx):
                    payload = _sample_payload_from_cyvcf2(v, self.samples, self._sample_to_idx)
                    self._sample_cache.put(idx, payload)
                    hydrated.append(idx)
        except Exception:
            pass
        finally:
            if vcf2 is not None:
                try:
                    vcf2.close()
                except Exception:
                    pass
        return hydrated

    def _run_unindexed_single_pass(self) -> None:
        """
        Single-pass Handle 2 worker for allowed unindexed VCFs (<= 100 MB):
        Streams all variant rows once sequentially into an eviction-free cache,
        emitting incremental hydration batches so visible rows auto-repaint quickly.
        """
        vcf2 = None
        batch: List[int] = []
        last_emit_t = time.monotonic()
        seen_version = -1
        prio_snapshot: Set[int] = set()
        try:
            vcf2 = cyvcf2.VCF(self.filepath)
            for idx, v in enumerate(vcf2):
                if self._stop_event.is_set() or self._stop_workers:
                    break
                if not self._sample_cache.contains(idx):
                    payload = _sample_payload_from_cyvcf2(v, self.samples, self._sample_to_idx)
                    self._sample_cache.put(idx, payload)
                batch.append(idx)

                if seen_version != self._priority_version:
                    with self._sample_cond:
                        seen_version = self._priority_version
                        prio_snapshot = set(self._priority_indices)

                is_prio = idx in prio_snapshot
                now = time.monotonic()
                should_flush = (
                    len(batch) >= 150
                    or (is_prio and (len(batch) >= 25 or (now - last_emit_t) >= 0.02))
                    or (batch and (now - last_emit_t) >= 0.06)
                )
                if should_flush:
                    emit_list = list(batch)
                    batch.clear()
                    last_emit_t = now
                    self._emit_hydration(emit_list)
            if batch and not self._stop_event.is_set() and not self._stop_workers:
                self._emit_hydration(list(batch))
        except (FileNotFoundError, OSError):
            pass
        except Exception:
            pass
        finally:
            self._unindexed_pass_done = True
            if vcf2 is not None:
                try:
                    vcf2.close()
                except Exception:
                    pass

    def _would_reuse_cursor(
        self,
        indices: Sequence[int],
        cursor: Optional[_TabixStreamCursor],
    ) -> bool:
        """Return True if hydrating ``indices`` can continue on ``cursor`` without re-seeking."""
        if cursor is None or cursor.exhausted or not indices:
            return False
        cur_pos = cursor.pending_pos if cursor.pending_v is not None else cursor.last_pos
        with self._site_lock:
            n_sites = len(self._site_records)
            first_idx: Optional[int] = None
            for raw_i in indices:
                i = int(raw_i)
                if 0 <= i < n_sites and not self._sample_cache.contains(i):
                    if first_idx is None or i < first_idx:
                        first_idx = i
            if first_idx is None:
                return True
            srec = self._site_records[first_idx]
        if srec.chrom != cursor.chrom:
            return False
        row_gap = first_idx - cursor.last_row_idx
        return (
            srec.pos >= cur_pos
            and (srec.pos - cur_pos) <= _TABIX_CURSOR_MAX_SKIP
            and row_gap <= _TABIX_CURSOR_MAX_SKIP_RECORDS
        )

    def _start_sample_hydration_worker(self) -> None:
        """Start Handle 2 worker: Tabix exact-index lookup if indexed, else single-pass full cache."""
        if not self.has_tabix:
            self._sample_thread = threading.Thread(
                target=self._run_unindexed_single_pass, daemon=True
            )
            self._sample_thread.start()
            return

        def _indexed_worker():
            tabix_vcf = None
            cursor_state: List[Optional[_TabixStreamCursor]] = [None]
            try:
                while not self._stop_event.is_set() and not self._stop_workers:
                    req_indices: Optional[List[int]] = None
                    req_version: int = 0
                    burst_start = 0.0
                    with self._sample_cond:
                        while (
                            self._pending_indices is None
                            and not self._stop_event.is_set()
                            and not self._stop_workers
                        ):
                            self._sample_cond.wait(timeout=0.25)
                        if self._stop_event.is_set() or self._stop_workers:
                            break

                        # Trailing debounce resets during scroll bursts, capped by max_wait_s
                        # so continuous scrolling still hydrates periodically without thrashing.
                        debounce_s = self._hydrate_debounce_s
                        burst_start = time.monotonic()
                        if debounce_s > 0:
                            max_wait_s = getattr(self, "_hydrate_max_wait_s", 0.15)
                            max_deadline = burst_start + max(debounce_s, max_wait_s)
                            deadline = min(burst_start + debounce_s, max_deadline)
                            while not self._stop_event.is_set() and not self._stop_workers:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    break
                                seen_ver = self._priority_version
                                self._sample_cond.wait(timeout=remaining)
                                if self._priority_version != seen_ver:
                                    deadline = min(time.monotonic() + debounce_s, max_deadline)
                        if self._stop_event.is_set() or self._stop_workers:
                            break

                        req_indices = self._pending_indices
                        req_version = self._priority_version
                        self._pending_indices = None

                    # If this target would force a fresh (reused=0) Tabix seek, wait for a
                    # slightly longer quiet pause so rapid continuous scrolls collapse into
                    # one seek instead of burning doomed req=0 seeks mid-flight.
                    if (
                        req_indices
                        and debounce_s > 0
                        and not self._would_reuse_cursor(req_indices, cursor_state[0])
                    ):
                        seek_debounce_s = getattr(self, "_hydrate_seek_debounce_s", 0.10)
                        seek_max_wait_s = getattr(self, "_hydrate_seek_max_wait_s", 0.50)
                        if seek_debounce_s > debounce_s:
                            seek_max_deadline = burst_start + max(seek_debounce_s, seek_max_wait_s)
                            seek_deadline = min(time.monotonic() + (seek_debounce_s - debounce_s), seek_max_deadline)
                            with self._sample_cond:
                                while not self._stop_event.is_set() and not self._stop_workers:
                                    remaining = seek_deadline - time.monotonic()
                                    if remaining <= 0:
                                        break
                                    seen_ver = self._priority_version
                                    self._sample_cond.wait(timeout=remaining)
                                    if self._priority_version != seen_ver:
                                        seek_deadline = min(time.monotonic() + seek_debounce_s, seek_max_deadline)
                                if self._pending_indices is not None:
                                    req_indices = self._pending_indices
                                    req_version = self._priority_version
                                    self._pending_indices = None
                            if self._stop_event.is_set() or self._stop_workers:
                                break

                    if req_indices:
                        if tabix_vcf is None:
                            try:
                                tabix_vcf = cyvcf2.VCF(self.filepath)
                                cursor_state[0] = None
                            except (FileNotFoundError, OSError):
                                break
                            except Exception:
                                continue
                        try:
                            hydrated = self._hydrate_indices_tabix(
                                req_indices,
                                tabix_vcf=tabix_vcf,
                                cancel_version=req_version,
                                cursor_state=cursor_state,
                            )
                        except (FileNotFoundError, OSError):
                            break
                        except Exception:
                            cursor_state[0] = None
                            try:
                                tabix_vcf.close()
                            except Exception:
                                pass
                            tabix_vcf = None
                            continue
                        if hydrated and not self._stop_event.is_set() and not self._stop_workers:
                            self._emit_hydration(hydrated)
            finally:
                cursor_state[0] = None
                if tabix_vcf is not None:
                    try:
                        tabix_vcf.close()
                    except Exception:
                        pass

        self._sample_thread = threading.Thread(target=_indexed_worker, daemon=True)
        self._sample_thread.start()

    def request_sample_indices(self, indices: Sequence[int]) -> None:
        """Schedule viewport hydration for exact global row indices, coalescing superseded scrolls."""
        if not self.samples or self._stop_event.is_set() or self._stop_workers:
            return
        raw_ints = [int(i) for i in indices if int(i) >= 0]
        missing = [i for i in raw_ints if not self._sample_cache.contains(i)]
        tracer = getattr(self, "_tabix_tracer", None)
        if tracer is not None:
            tracer.record_request(len(raw_ints) - len(missing), len(missing))
        if not missing:
            return
        anchor = (min(missing) + max(missing)) // 2
        prev_anchor = getattr(self, "_last_req_anchor", None)
        if prev_anchor is not None:
            if anchor > prev_anchor:
                self._scroll_dir = 1
            elif anchor < prev_anchor:
                self._scroll_dir = -1
        self._last_req_anchor = anchor
        with self._sample_cond:
            self._priority_indices = set(missing)
            self._priority_version += 1
            self._pending_indices = missing
            self._sample_cond.notify_all()

    def request_sample_hydration(self, offset: int, limit: int = 100) -> None:
        """Schedule viewport-scoped sample hydration for [offset, offset + limit)."""
        if not self.samples or limit <= 0 or self._stop_event.is_set() or self._stop_workers:
            return
        start = max(0, int(offset))
        self.request_sample_indices(range(start, start + int(limit)))

    def set_visible_rows(self, visible_rows: int) -> None:
        """Track viewport height so read-ahead prefetch scales to max(200, 4 * visible_rows)."""
        self._visible_rows = max(1, int(visible_rows))

    def set_focus_row(self, row_idx: int) -> None:
        """Track active cursor row and infer scroll direction for read-ahead prefetch."""
        new_row = max(0, int(row_idx))
        if new_row > self._focus_row:
            self._scroll_dir = 1
        elif new_row < self._focus_row:
            self._scroll_dir = -1
        self._focus_row = new_row

    def add_hydration_callback(self, cb: Callable[[List[int]], None]) -> None:
        self._hydration_callbacks.append(cb)

    def add_progress_callback(self, cb: Callable[[int], None]) -> None:
        self._progress_callbacks.append(cb)
        if self._total_variants_count is not None:
            try:
                cb(self._total_variants_count)
            except Exception:
                pass

    def add_total_variants_callback(self, cb: Callable[[int], None]) -> None:
        if self._total_variants_count is not None:
            try:
                cb(self._total_variants_count)
            except Exception:
                pass
        else:
            self._count_callbacks.append(cb)

    @property
    def total_variants_ready(self) -> bool:
        return self._total_variants_count is not None

    def get_total_variants_async(self) -> Optional[int]:
        return self._total_variants_count

    def get_site_count(self) -> int:
        """Return number of Handle 1 site rows currently available in memory."""
        if self._records:
            return len(self._records)
        with self._site_lock:
            return len(self._site_records)

    def get_site_slice(self, offset: int = 0, limit: Optional[int] = None) -> List[Any]:
        """Return raw Handle 1 site objects (_MinimalSite or VariantRecord) without extra allocation."""
        if offset < 0:
            offset = 0
        if self._records:
            return self._records[offset:] if limit is None else self._records[offset: offset + limit]
        with self._site_lock:
            if limit is None:
                return self._site_records[offset:]
            return self._site_records[offset: offset + limit]

    def get_site_column_batches(
        self,
        from_row: int = 0,
    ) -> List[Tuple[int, int, Tuple[List[Any], ...]]]:
        """Return references to pre-extracted Handle 1 column batches overlapping [from_row, end)."""
        if self._records:
            return []
        if from_row < 0:
            from_row = 0
        with self._site_lock:
            if not self._site_col_batches:
                return []
            idx = max(0, bisect_right(self._site_col_starts, from_row) - 1)
            start_row, batch_len, _ = self._site_col_batches[idx]
            if start_row + batch_len <= from_row:
                idx += 1
            if idx >= len(self._site_col_batches):
                return []
            return self._site_col_batches[idx:]

    def _wait_for_site_index(self, target_count: int) -> None:
        while not self._site_stream_done and not self._stop_event.is_set() and not self._stop_workers:
            with self._site_lock:
                if len(self._site_records) >= target_count:
                    return
            time.sleep(0.002)

    def _preload_all_records(self) -> None:
        if self._records:
            return
        self._records = self.get_records(0, None)

    @property
    def total_variants(self) -> int:
        if self._total_variants_count is not None:
            return self._total_variants_count
        if self._records:
            return len(self._records)
        if self._stop_event.is_set() or self._stop_workers:
            with self._site_lock:
                return len(self._site_records)
        if self._site_thread and self._site_thread.is_alive():
            self._site_thread.join()
        if self._total_variants_count is not None:
            return self._total_variants_count
        with self._site_lock:
            return len(self._site_records)

    @property
    def total_samples(self) -> int:
        return len(self.samples)

    def get_hydrated_record(self, row_idx: int) -> Optional[VariantRecord]:
        """Return VariantRecord at row_idx with cached sample payload attached if hydrated."""
        with self._site_lock:
            if row_idx < 0 or row_idx >= len(self._site_records):
                return None
            raw_site = self._site_records[row_idx]
        site_rec = self._materialize_site(row_idx, raw_site)
        if not self.samples:
            site_rec.samples_loaded = True
            return site_rec
        payload = self._sample_cache.get(row_idx)
        if payload is not None:
            return site_rec.with_samples(payload)
        return site_rec

    def get_slice(
        self,
        offset: int = 0,
        limit: int = 100,
        allow_placeholder: bool = False,
    ) -> List[VariantRecord]:
        """Windowed variant slice retrieval combining Handle 1 site store + viewport LRU cache."""
        if offset < 0:
            offset = 0

        if self._records and len(self._records) > offset:
            return self._records[offset: offset + limit]

        self._wait_for_site_index(offset + limit)

        with self._site_lock:
            site_slice = self._site_records[offset: offset + limit]

        if not site_slice:
            return []

        materialized = [
            self._materialize_site(offset + j, raw_site)
            for j, raw_site in enumerate(site_slice)
        ]

        if not self.samples:
            for sr in materialized:
                sr.samples_loaded = True
            return materialized

        if not allow_placeholder:
            missing_any = any(
                not self._sample_cache.contains(offset + j) for j in range(len(materialized))
            )
            if missing_any:
                self._hydrate_window_sync(offset, len(materialized))

        result: List[VariantRecord] = []
        need_async_hydrate = False
        for j, site_rec in enumerate(materialized):
            row_idx = offset + j
            payload = self._sample_cache.get(row_idx)
            if payload is not None:
                result.append(site_rec.with_samples(payload))
            else:
                result.append(site_rec)
                need_async_hydrate = True

        if allow_placeholder and need_async_hydrate:
            self.request_sample_hydration(offset, len(materialized))

        return result

    def get_records(self, offset: int = 0, limit: Optional[int] = None) -> List[VariantRecord]:
        """Retrieve variant records (windowed if limit is given, else full file via cyvcf2)."""
        if limit is not None:
            return self.get_slice(offset, limit, allow_placeholder=False)

        if not self._records:
            all_records: List[VariantRecord] = []
            vcf = cyvcf2.VCF(self.filepath)
            try:
                for idx, v in enumerate(vcf):
                    rec = _full_record_from_cyvcf2(v, self.samples)
                    all_records.append(rec)
                    if self.samples:
                        self._sample_cache.put(idx, {
                            "info": rec.info,
                            "format_keys": rec.format_keys,
                            "sample_data": rec.sample_data,
                            "genotypes": rec.genotypes,
                            "depths": rec.depths,
                            "ad": rec.ad,
                        })
            finally:
                try:
                    vcf.close()
                except Exception:
                    pass

            self._records = all_records
            self._total_variants_count = len(self._records)

        return self._records[offset:]

    def query_region(self, chrom: str, start: int, end: int, limit: int = 500) -> List[VariantRecord]:
        """Query variants in a genomic interval chrom:start-end via cyvcf2."""
        if self.has_tabix:
            vcf = cyvcf2.VCF(self.filepath)
            records: List[VariantRecord] = []
            try:
                for v in vcf(f"{chrom}:{start}-{end}"):
                    records.append(_full_record_from_cyvcf2(v, self.samples))
                    if len(records) >= limit:
                        break
                return records
            except Exception:
                pass
            finally:
                try:
                    vcf.close()
                except Exception:
                    pass

        records = []
        vcf = cyvcf2.VCF(self.filepath)
        try:
            for v in vcf:
                if v.CHROM == chrom:
                    pos = int(v.POS)
                    if pos > end and records:
                        break
                    if start <= pos <= end:
                        records.append(_full_record_from_cyvcf2(v, self.samples))
                        if len(records) >= limit:
                            break
                elif records:
                    break
        finally:
            try:
                vcf.close()
            except Exception:
                pass
        return records

    def filter_records(
        self,
        min_qual: Optional[float] = None,
        min_depth: Optional[int] = None,
        variant_type: Optional[str] = None,
        filter_status: Optional[str] = None,
        search_query: Optional[str] = None,
        limit: int = 200,
    ) -> List[VariantRecord]:
        """Filter variants directly on minimal site records, hydrating only matched rows."""
        def _match_site(r: Any) -> bool:
            if min_qual is not None and r.qual is not None and r.qual < min_qual:
                return False
            if variant_type and variant_type != "ALL":
                if variant_type == "SNP" and r.is_indel:
                    return False
                if variant_type == "INDEL" and not r.is_indel:
                    return False
                if variant_type == "MULTI_ALLELIC" and not r.is_multiallelic:
                    return False
                if variant_type == "DRUG_RESISTANT":
                    if hasattr(r, "drug_annotation"):
                        if not r.drug_annotation:
                            return False
                    else:
                        if not MalariaAnnotationDB.lookup(r.chrom, r.pos, r.ref, r.alt_str):
                            return False
            if filter_status and filter_status != "ALL":
                if r.filter != filter_status:
                    return False
            if search_query:
                q = search_query.lower()
                if q in r.chrom.lower() or str(r.pos) in q:
                    return True
                rec_full = r if isinstance(r, VariantRecord) else r.to_variant_record()
                matches = (
                    q in rec_full.gene.lower()
                    or q in rec_full.drug.lower()
                    or q in rec_full.mutation.lower()
                )
                if not matches:
                    return False
            return True

        def _match_depth(r: VariantRecord) -> bool:
            if min_depth is None:
                return True
            total_dp = sum(r.depths.values())
            mean_dp = total_dp / len(r.depths) if r.depths else 0
            return mean_dp >= min_depth

        if self._records:
            filtered: List[VariantRecord] = []
            for r in self._records:
                if _match_site(r) and _match_depth(r):
                    filtered.append(r)
                    if limit and len(filtered) >= limit:
                        break
            return filtered

        matched_indices: List[int] = []
        idx = 0
        while not self._stop_event.is_set() and not self._stop_workers:
            with self._site_lock:
                avail = len(self._site_records)
                done = self._site_stream_done
                batch = self._site_records[idx:avail]
            for offset_j, site_rec in enumerate(batch):
                row_i = idx + offset_j
                if _match_site(site_rec):
                    if min_depth is not None:
                        if not self._sample_cache.contains(row_i):
                            self._hydrate_window_sync(row_i, 1)
                        hydrated_r = self.get_hydrated_record(row_i)
                        if hydrated_r and _match_depth(hydrated_r):
                            matched_indices.append(row_i)
                    else:
                        matched_indices.append(row_i)
                    if limit and len(matched_indices) >= limit:
                        break
            idx = avail
            if (limit and len(matched_indices) >= limit) or done:
                break
            time.sleep(0.002)

        results: List[VariantRecord] = []
        if matched_indices and self.samples:
            for row_i in matched_indices:
                if not self._sample_cache.contains(row_i):
                    self._hydrate_window_sync(row_i, 1)
                rec = self.get_hydrated_record(row_i)
                if rec:
                    results.append(rec)
        else:
            for row_i in matched_indices:
                rec = self.get_hydrated_record(row_i)
                if rec:
                    results.append(rec)
        return results

    def close(self, wait: bool = True, timeout: float = 0.2) -> None:
        self._stop_workers = True
        self._stop_event.set()
        self._progress_callbacks.clear()
        self._count_callbacks.clear()
        self._hydration_callbacks.clear()
        with self._sample_cond:
            self._pending_indices = None
            self._priority_indices.clear()
            self._sample_cond.notify_all()
        if not wait:
            return
        cur = threading.current_thread()
        for t in (self._sample_thread, self._site_thread):
            if t is not None and t is not cur and t.is_alive():
                try:
                    t.join(timeout=timeout)
                except Exception:
                    pass
        tracer = getattr(self, "_tabix_tracer", None)
        if tracer is not None:
            tracer.close()
