"""The PASS/LowQual labelling and low-depth masking in ont_lsdv.

The real tools (bcftools, samtools, Medaka) were checked on barcode15. These
tests pin down the logic around them -- which command runs, which option is
added, which note is written -- with a fake run context that records commands
instead of starting containers.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.pipelines.ont_lsdv import consensus, report, variant


class FakeContext:
    def __init__(self, work_dir: Path, params: dict, mask_lines: int = 3, n_bases: int = 5):
        self.work_dir = work_dir
        self.params = params
        self.result = SimpleNamespace(metrics={})
        self.commands: list[list[str]] = []
        self.mask_lines = mask_lines
        self.n_bases = n_bases

    def param(self, key, default=None):
        return self.params.get(key, default)

    def metric(self, key, value):
        self.result.metrics[key] = value

    def log(self, message):
        pass

    def run(self, spec, argv, env=None, stdout_path=None):
        argv = list(argv)
        self.commands.append(argv)
        # Stand in for the files the real tools would leave behind.
        if env and "MASK" in env:
            Path(env["MASK"]).write_text("NC_003027.1\t0\t1\n" * self.mask_lines)
        if "-o" in argv:
            Path(argv[argv.index("-o") + 1]).touch()
        if stdout_path:
            Path(stdout_path).touch()
        if argv[:2] == ["medaka", "sequence"]:
            Path(argv[-1]).write_text(">c\n" + "A" * 10 + "N" * self.n_bases + "\n")

    def ran(self, *words):
        return [c for c in self.commands if all(w in c for w in words)]

    def depth_commands(self):
        return [c for c in self.commands if "samtools depth" in " ".join(c)]


def _vcf(tmp_path):
    vcf = tmp_path / "calls.vcf.gz"
    vcf.touch()
    return vcf


# ------------------------------------------------------------ PASS/LowQual

def test_bcftools_calls_are_labelled_with_qual_20(tmp_path):
    ctx = FakeContext(tmp_path, {})
    variant._mark(ctx, "bcftools", _vcf(tmp_path))

    (cmd,) = ctx.ran("bcftools", "filter")
    assert cmd[cmd.index("-s") + 1] == "LowQual"
    assert cmd[cmd.index("-i") + 1] == "QUAL>=20"
    assert ctx.result.metrics["variant_filter"] == "QUAL>=20"


@pytest.mark.parametrize("tool", ["clair3", "medaka"])
def test_clair3_and_medaka_keep_their_own_labels(tmp_path, tool):
    ctx = FakeContext(tmp_path, {})
    variant._mark(ctx, tool, _vcf(tmp_path))

    assert ctx.ran("bcftools", "filter") == []
    assert "variant_filter" not in ctx.result.metrics


@pytest.mark.parametrize(
    ("caller", "consensus_tool", "note"),
    [
        ("bcftools", "bcftools", "PASS = QUAL >= 20; only PASS used in consensus"),
        ("clair3", "bcftools", "clair3's own PASS/LowQual labels; only PASS with AF >= 0.5 used in consensus"),
        ("medaka", "bcftools", "medaka's own PASS/LowQual labels; only PASS used in consensus"),
        ("bcftools", "medaka",
         "PASS = QUAL >= 20; labels for review, Medaka builds the consensus from the reads"),
        ("clair3", "medaka",
         "clair3's own PASS/LowQual labels; for review, Medaka builds the consensus from the reads"),
    ],
)
def test_filter_note_depends_on_the_consensus_tool(tmp_path, caller, consensus_tool, note):
    ctx = FakeContext(tmp_path, {"consensus.tool": consensus_tool})
    variant._mark(ctx, caller, _vcf(tmp_path))

    assert ctx.result.metrics["variant_filter_note"] == note


def test_clair3_filter_note_without_af_rule(tmp_path):
    ctx = FakeContext(tmp_path, {"consensus.min_af": 0})
    variant._mark(ctx, "clair3", _vcf(tmp_path))

    assert ctx.result.metrics["variant_filter_note"] == \
        "clair3's own PASS/LowQual labels; only PASS used in consensus"


# --------------------------------------------------------- bcftools consensus

def test_bcftools_consensus_masks_low_depth(tmp_path):
    ctx = FakeContext(tmp_path, {"consensus.min_depth": 20}, mask_lines=3)
    consensus._bcftools(ctx, tmp_path / "a.bam", _vcf(tmp_path), tmp_path / "ref.fasta")

    (depth,) = ctx.depth_commands()
    assert "samtools depth -aa -J -d 0" in " ".join(depth)
    (cmd,) = ctx.ran("bcftools", "consensus")
    assert cmd[cmd.index("-m") + 1].endswith("low_depth_mask.bed")
    assert ctx.result.metrics["consensus_masked_positions"] == 3
    assert ctx.result.metrics["consensus_mask_note"] == "N = depth < 20 reads"


def test_bcftools_consensus_uses_pass_calls_even_with_masking_off(tmp_path):
    ctx = FakeContext(tmp_path, {"consensus.min_depth": 0})
    consensus._bcftools(ctx, tmp_path / "a.bam", _vcf(tmp_path), tmp_path / "ref.fasta")

    assert ctx.depth_commands() == []
    (cmd,) = ctx.ran("bcftools", "consensus")
    assert "-m" not in cmd
    assert cmd[-1].endswith("variants.pass.vcf.gz")
    assert ctx.ran("bcftools", "view", "-f", "PASS")
    assert ctx.result.metrics["consensus_mask_note"] == "masking off (min depth = 0)"


def test_empty_mask_adds_no_mask_option(tmp_path):
    ctx = FakeContext(tmp_path, {"consensus.min_depth": 20}, mask_lines=0)
    consensus._bcftools(ctx, tmp_path / "a.bam", _vcf(tmp_path), tmp_path / "ref.fasta")

    (cmd,) = ctx.ran("bcftools", "consensus")
    assert "-m" not in cmd
    assert ctx.result.metrics["consensus_masked_positions"] == 0


# ------------------------------------------- Clair3 allele-frequency filter

def _pass_view(ctx):
    """The bcftools view that writes the VCF handed to bcftools consensus."""
    (cmd,) = [c for c in ctx.ran("bcftools", "view", "-f", "PASS") if "-o" in c]
    return cmd


def test_clair3_consensus_needs_af_half_by_default(tmp_path):
    ctx = FakeContext(tmp_path, {"variant.tool": "clair3"})
    consensus._bcftools(ctx, tmp_path / "a.bam", _vcf(tmp_path), tmp_path / "ref.fasta")

    view = _pass_view(ctx)
    assert view[view.index("-i") + 1] == "FMT/AF>=0.5"
    (count,) = [c for c in ctx.ran("bcftools", "view", "-H") if "-e" in c]
    assert count[count.index("-e") + 1] == "FMT/AF>=0.5"
    assert ctx.result.metrics["consensus_min_af"] == 0.5
    assert ctx.result.metrics["consensus_low_af_skipped"] == 0


def test_clair3_min_af_is_configurable(tmp_path):
    ctx = FakeContext(tmp_path, {"variant.tool": "clair3", "consensus.min_af": 0.7})
    consensus._bcftools(ctx, tmp_path / "a.bam", _vcf(tmp_path), tmp_path / "ref.fasta")

    view = _pass_view(ctx)
    assert view[view.index("-i") + 1] == "FMT/AF>=0.7"


@pytest.mark.parametrize(
    "params",
    [{"variant.tool": "bcftools"}, {"variant.tool": "medaka"}, {"variant.tool": "clair3", "consensus.min_af": 0}],
)
def test_af_filter_only_for_clair3_and_can_be_turned_off(tmp_path, params):
    ctx = FakeContext(tmp_path, params)
    consensus._bcftools(ctx, tmp_path / "a.bam", _vcf(tmp_path), tmp_path / "ref.fasta")

    assert "-i" not in _pass_view(ctx)
    assert ctx.ran("bcftools", "view", "-H") == []
    assert "consensus_low_af_skipped" not in ctx.result.metrics


# ----------------------------------------------------------- Medaka consensus

def _medaka(tmp_path, params, **kwargs):
    params = {"variant.tool": "clair3", **params}
    ctx = FakeContext(tmp_path, params, **kwargs)
    consensus._medaka(ctx, tmp_path / "a.bam", tmp_path / "ref.fasta")
    return ctx


def test_medaka_consensus_fills_low_depth_with_n(tmp_path):
    ctx = _medaka(tmp_path, {"consensus.min_depth": 20}, n_bases=7)

    (cmd,) = ctx.ran("medaka", "sequence")
    assert cmd[cmd.index("--min_depth") + 1] == "20"
    assert cmd[cmd.index("--fill_char") + 1] == "N"
    assert ctx.result.metrics["consensus_n_bases"] == 7
    assert "consensus_masked_positions" not in ctx.result.metrics


def test_medaka_consensus_unchanged_with_masking_off(tmp_path):
    ctx = _medaka(tmp_path, {"consensus.min_depth": 0})

    (cmd,) = ctx.ran("medaka", "sequence")
    assert "--min_depth" not in cmd
    assert "--fill_char" not in cmd


# --------------------------------------------------------------- report line

def test_report_line_for_bcftools_consensus(tmp_path):
    ctx = FakeContext(tmp_path, {"consensus.min_depth": 20}, mask_lines=3100)
    consensus._bcftools(ctx, tmp_path / "a.bam", _vcf(tmp_path), tmp_path / "ref.fasta")

    assert report._mask_text(ctx) == "N = depth < 20 reads (3100 positions masked)"


def test_report_line_for_medaka_consensus(tmp_path):
    ctx = _medaka(tmp_path, {"consensus.min_depth": 20}, n_bases=4642)

    assert report._mask_text(ctx) == "N = depth < 20 reads, counted by Medaka (4642 N in consensus)"
