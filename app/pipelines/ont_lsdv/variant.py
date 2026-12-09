"""Variant calling: bcftools, Medaka or Clair3."""

from __future__ import annotations

from pathlib import Path

from ...runtime.context import RunContext
from ...runtime.runner import sh
from . import specs
from .common import called_vcf, clair3_min_af, ensure_indexed_vcf, medaka_inference_argv, threads


def run(ctx: RunContext, bam: Path, reference: Path) -> Path:
    tool = str(ctx.param("variant.tool", "clair3")).lower()

    with ctx.stage("variant"):
        callers = {
            "bcftools": _bcftools,
            "medaka": _medaka,
            "clair3": _clair3,
        }
        if tool not in callers:
            raise ValueError(f"unsupported variant caller: {tool}")

        callers[tool](ctx, bam, reference)

        vcf = called_vcf(ctx)
        ctx.require(vcf, hint=f"{tool} produced no VCF at {vcf}")
        ctx.metric("variant_caller", tool)

        # Normalise inside the stage rather than after it. bcftools consensus
        # and snpEff both require a bgzip-compressed, indexed VCF and what a
        # caller leaves behind varies -- Clair3 bgzips but does not index. Doing
        # it here means a failure is attributed to `variant` instead of to no
        # stage at all, and no downstream stage has to know which caller ran.
        vcf = ensure_indexed_vcf(ctx, vcf)
        _set_sample_name(ctx, vcf)
        _mark(ctx, tool, vcf)

    return vcf


def _set_sample_name(ctx: RunContext, vcf: Path) -> None:
    """Rename the VCF's sample column to `sample_name`, or the run id.

    Each caller picks its own name -- Clair3 and Medaka write SAMPLE, bcftools
    takes it from the BAM -- so renaming once here, after calling, gives the
    same result whichever ran. Only the #CHROM header line changes; the file
    keeps its path so consensus, annotation and the artifact are unaffected.
    """
    name = str(ctx.param("sample_name", "") or "").strip() or ctx.run_id

    listed = ctx.work_dir / "vcf_samples.txt"
    ctx.run(specs.BCFTOOLS, ["bcftools", "query", "-l", str(vcf)], stdout_path=listed)
    samples = [line for line in listed.read_text().splitlines() if line.strip()]
    if len(samples) != 1:
        # A sites-only VCF has no sample column to rename; more than one would
        # make a single name ambiguous. Leave either untouched.
        ctx.log(f"[variant] sample name not set: VCF has {len(samples)} sample columns")
        return

    names = ctx.work_dir / "vcf_sample_name.txt"
    names.write_text(name + "\n")
    renamed = vcf.with_name("renamed." + vcf.name)
    ctx.run(specs.BCFTOOLS, ["bcftools", "reheader", "-s", str(names), "-o", str(renamed), str(vcf)])
    renamed.replace(vcf)
    ctx.run(specs.BCFTOOLS, ["bcftools", "index", "-f", "-t", str(vcf)])


def _mark(ctx: RunContext, tool: str, vcf: Path) -> None:
    """Make sure every call is labelled PASS or LowQual.

    Clair3 and Medaka already write their own labels, which are kept as they
    are. bcftools writes none ("."), so its calls get a fixed rule. Nothing is
    removed: annotation and the report see every call, the bcftools consensus
    takes only PASS.
    """
    # The second half of the note says whether the labels shaped the
    # consensus: the bcftools consensus applies PASS calls only, Medaka builds
    # its consensus from the reads.
    if str(ctx.param("consensus.tool", "bcftools")).lower() == "medaka":
        effect = "labels for review, Medaka builds the consensus from the reads"
    else:
        effect = "only PASS used in consensus"

    if tool != "bcftools":
        own_effect = effect.replace("labels for review", "for review")
        min_af = clair3_min_af(ctx)
        if tool == "clair3" and own_effect == "only PASS used in consensus" and min_af > 0:
            own_effect = f"only PASS with AF >= {min_af:g} used in consensus"
        ctx.metric("variant_filter_note", f"{tool}'s own PASS/LowQual labels; {own_effect}")
        return

    expr = "QUAL>=20"
    marked = vcf.with_name("marked." + vcf.name)
    ctx.run(specs.BCFTOOLS, ["bcftools", "filter", "-s", "LowQual", "-i", expr,
                             "-Oz", "-o", str(marked), str(vcf)])
    marked.replace(vcf)
    ctx.run(specs.BCFTOOLS, ["bcftools", "index", "-f", "-t", str(vcf)])
    ctx.metric("variant_filter", expr)
    ctx.metric("variant_filter_note", f"PASS = QUAL >= 20; {effect}")


# ---------------------------------------------------------------- bcftools

def _bcftools(ctx: RunContext, bam: Path, reference: Path) -> None:
    output = ctx.work_dir / "variants.bcftools.vcf.gz"

    # --ploidy 1: LSDV is a haploid dsDNA virus. The original omitted this, so
    # bcftools applied its diploid default and emitted heterozygous genotypes
    # that cannot exist in a viral genome.
    ctx.run(
        specs.BCFTOOLS,
        sh('bcftools mpileup -Ou -f "$REF" --max-depth "$MAXDP" "$BAM" '
           '| bcftools call -m -v --ploidy "$PLOIDY" -Oz -o "$OUT"'),
        env={
            "REF": str(reference),
            "BAM": str(bam),
            "OUT": str(output),
            "MAXDP": str(int(ctx.param("bcftools.max_depth", 1000))),
            "PLOIDY": str(int(ctx.param("bcftools.ploidy", 1))),
        },
    )
    ctx.run(specs.BCFTOOLS, ["bcftools", "index", "-f", "-t", str(output)])


# ------------------------------------------------------------------ Medaka

def _medaka(ctx: RunContext, bam: Path, reference: Path) -> None:
    """Medaka's three-step API, run over the alignment.

    It replaces the deprecated `medaka_variant` wrapper, which consumed reads
    rather than an alignment -- so primer trimming could not reach it, and the
    caller had to remember to hand it the *filtered* FASTQ or the two stages
    silently saw different input.
    """
    outdir = ctx.work_dir / "medaka"
    outdir.mkdir(parents=True, exist_ok=True)

    predictions = outdir / "predictions.hdf"
    vcf = outdir / "medaka.vcf"

    ctx.run(specs.MEDAKA, medaka_inference_argv(ctx, bam, predictions))
    ctx.run(specs.MEDAKA, ["medaka", "vcf", str(predictions), str(reference), str(vcf)])

    # `medaka vcf` writes plain text, and called_vcf() has to name a file that
    # exists by the time run() asserts on it.
    ensure_indexed_vcf(ctx, vcf)


# ------------------------------------------------------------------ Clair3

def _clair3(ctx: RunContext, bam: Path, reference: Path) -> None:
    outdir = ctx.work_dir / "clair3"
    outdir.mkdir(parents=True, exist_ok=True)

    # --include_all_ctgs is essential here. Clair3 defaults to human contig
    # names (chr1-22, X, Y); without this flag it finds no matching contig in a
    # viral reference and exits successfully having called nothing.
    ctx.run(
        # Reset the image ENTRYPOINT so the script receives these arguments
        # directly rather than having them appended to the image's own command.
        specs.CLAIR3.with_(entrypoint=""),
        [
            "/opt/bin/run_clair3.sh",
            f"--bam_fn={bam}",
            f"--ref_fn={reference}",
            f"--model_path={ctx.param('clair3.model_path', '/opt/models/ont')}",
            f"--threads={threads(ctx, specs.CLAIR3.cpus)}",
            f"--platform={ctx.param('clair3.platform', 'ont')}",
            f"--output={outdir}",
            "--include_all_ctgs",
            "--haploid_precise",
        ],
    )
