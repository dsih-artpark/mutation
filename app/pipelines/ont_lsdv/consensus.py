"""Consensus sequence generation: bcftools or Medaka."""

from __future__ import annotations

from pathlib import Path

from ...runtime.context import RunContext
from ...runtime.runner import sh
from . import specs
from .common import clair3_min_af, medaka_inference_argv


def run(ctx: RunContext, bam: Path, vcf: Path, reference: Path) -> Path | None:
    tool = str(ctx.param("consensus.tool", "bcftools")).lower()

    with ctx.stage("consensus"):
        if tool == "bcftools":
            consensus = _bcftools(ctx, bam, vcf, reference)
        elif tool == "medaka":
            consensus = _medaka(ctx, bam, reference)
        else:
            raise ValueError(f"unsupported consensus tool: {tool}")

        ctx.require(consensus)
        ctx.metric("consensus_tool", tool)
        _record_consensus_metrics(ctx, consensus)

    return ctx.artifact(consensus, kind="consensus", label="Consensus sequence")


def _bcftools(ctx: RunContext, bam: Path, vcf: Path, reference: Path) -> Path:
    # `vcf` arrives bgzip-compressed and indexed: the pipeline normalises the
    # caller's output once, before any stage reads it. bcftools consensus
    # accepts nothing else, and the original handed it a plain .vcf on the
    # Medaka path, so consensus generation only ever worked under bcftools.
    output = ctx.work_dir / "consensus.fasta"
    mask_bed = ctx.work_dir / "low_depth_mask.bed"
    min_depth = _min_depth(ctx)

    argv = ["bcftools", "consensus", "-f", str(reference)]
    if min_depth > 0:
        # Masking during consensus, not after it: bcftools reads the mask in
        # reference coordinates while it applies the variants, so an indel
        # upstream cannot shift the N onto the wrong bases.
        ctx.run(
            specs.BCFTOOLS,
            sh('samtools depth -aa -J -d 0 "$BAM" '
               '| awk -v min="$MIN_DEPTH" \'$3 < min { print $1 "\\t" ($2 - 1) "\\t" $2 }\' '
               '> "$MASK"'),
            env={"BAM": str(bam), "MIN_DEPTH": str(min_depth), "MASK": str(mask_bed)},
        )
        masked = sum(1 for line in mask_bed.read_text(errors="replace").splitlines() if line.strip())
        if masked:
            argv += ["-m", str(mask_bed)]
        ctx.metric("consensus_masked_positions", masked)
        ctx.metric("consensus_mask_note", f"N = depth < {min_depth} reads")

    # Only PASS calls go into the consensus. Every call is labelled by now
    # (Clair3/Medaka themselves, bcftools by the variant stage), and LowQual
    # calls stay in the published VCF for review.
    pass_vcf = ctx.work_dir / "variants.pass.vcf.gz"
    view = ["bcftools", "view", "-f", "PASS"]
    caller = str(ctx.param("variant.tool", "clair3")).lower()
    min_af = clair3_min_af(ctx)
    if caller == "clair3" and min_af > 0:
        # Clair3 also labels PASS the minority calls it forces to GT 1, so a
        # PASS call must be backed by enough of the reads as well. The skipped
        # calls stay in the published VCF.
        ctx.metric("consensus_min_af", min_af)
        skipped = ctx.work_dir / "variants.low_af.txt"
        ctx.run(specs.BCFTOOLS, ["bcftools", "view", "-H", "-f", "PASS", "-e", f"FMT/AF>={min_af:g}",
                                 str(vcf)], stdout_path=skipped)
        ctx.metric("consensus_low_af_skipped",
                   sum(1 for line in skipped.read_text(errors="replace").splitlines() if line.strip()))
        view += ["-i", f"FMT/AF>={min_af:g}"]
    ctx.run(specs.BCFTOOLS, view + ["-Oz", "-o", str(pass_vcf), str(vcf)])
    ctx.run(specs.BCFTOOLS, ["bcftools", "index", "-f", "-t", str(pass_vcf)])

    argv.append(str(pass_vcf))
    ctx.run(specs.BCFTOOLS, argv, stdout_path=output)
    return output


def _medaka(ctx: RunContext, bam: Path, reference: Path) -> Path:
    # Same directory as the variant path on purpose: inference is the expensive
    # step, and sharing medaka/ lets the consensus reuse its predictions.
    outdir = ctx.work_dir / "medaka"
    outdir.mkdir(parents=True, exist_ok=True)

    predictions = outdir / "predictions.hdf"
    output = outdir / "consensus.fasta"

    # Upstream deletes a stale predictions.hdf before every inference. We have
    # nothing to delete: work_dir is created per run and destroyed with it, so
    # the only file that can be here is the one this run's variant stage wrote.
    # The caller check states that dependency rather than inferring it from a
    # file's mere presence.
    caller = str(ctx.param("variant.tool", "clair3")).lower()
    reused = caller == "medaka" and predictions.exists()
    if reused:
        ctx.log("[consensus] reusing the Medaka predictions from variant calling")
    else:
        ctx.run(specs.MEDAKA, medaka_inference_argv(ctx, bam, predictions))

    argv = ["medaka", "sequence"]
    min_depth = _min_depth(ctx)
    if min_depth > 0:
        # Medaka checks depth per reference column before it stitches the
        # sequence, so indels cannot shift the N. Without --fill_char the
        # low-depth sites would be filled with reference bases instead.
        # Medaka counts only reads with MAPQ >= 1, so at LSDV's terminal
        # repeats it masks more than the bcftools path does.
        argv += ["--min_depth", str(min_depth), "--fill_char", "N"]
        ctx.metric("consensus_mask_note", f"N = depth < {min_depth} reads, counted by Medaka")
    ctx.run(specs.MEDAKA, argv + [str(predictions), str(reference), str(output)])
    if min_depth > 0:
        # Every N in the output, which also covers gaps with no coverage at
        # all -- so it is reported as "N in consensus", not "positions masked".
        sequence = "".join(line.strip() for line in output.read_text(errors="replace").splitlines()
                           if not line.startswith(">"))
        ctx.metric("consensus_n_bases", sequence.upper().count("N"))
    return output


def _min_depth(ctx: RunContext) -> int:
    min_depth = int(ctx.param("consensus.min_depth", 20))
    ctx.metric("consensus_min_depth_mask", min_depth)
    if min_depth <= 0:
        ctx.metric("consensus_mask_note", "masking off (min depth = 0)")
    return min_depth


def _record_consensus_metrics(ctx: RunContext, consensus: Path) -> None:
    """Ambiguous-base fraction is the headline quality number for a consensus
    genome -- a sequence that is 40% N should not be read as a result."""
    try:
        sequence = "".join(
            line.strip()
            for line in consensus.read_text(errors="replace").splitlines()
            if not line.startswith(">")
        )
    except OSError:
        return

    if not sequence:
        return

    ambiguous = sum(sequence.upper().count(base) for base in ("N", "-"))
    ctx.metric("consensus_length", len(sequence))
    ctx.metric("consensus_ambiguous_bases", ambiguous)
    ctx.metric("consensus_completeness_percent", round((1 - ambiguous / len(sequence)) * 100, 2))
