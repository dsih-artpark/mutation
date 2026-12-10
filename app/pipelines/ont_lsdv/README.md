# Oxford Nanopore LSDV Pipeline (`ont-lsdv`)

> **Nanopore FASTQ → QC → minimap2 alignment → optional primer trimming → variant calling → consensus → snpEff annotation → interactive visualisation.**

* **Reference**: LSDV RefSeq [`NC_003027.1`](https://www.ncbi.nlm.nih.gov/nuccore/NC_003027.1)
* **Input**: one Nanopore FASTQ (`.fastq`, `.fq`, `.fastq.gz`, `.fq.gz`), plus a primer file when primer trimming is on
* **Version**: `1.4.1`

---

## 🔄 Stages

```text
prepare → qc → align → primer → variant → consensus → annotate → visualise → report
```

| Stage | Tools | Output |
|---|---|---|
| `qc` | NanoPlot or fastp (+ NanoFilt) | QC report |
| `align` | minimap2 → samtools | sorted BAM |
| `primer` | ARTIC align_trim or BAMClipper (optional) | primer-trimmed BAM |
| `variant` | Clair3 (default), Medaka or bcftools | VCF with every call labelled PASS/LowQual, sample column renamed to `sample_name` |
| `consensus` | bcftools (default) or Medaka | consensus FASTA, low-depth regions masked with `N` |
| `annotate` | snpEff (LSDV) | `annotated.vcf` |
| `visualise` | Plotly | `visualization.html` |
| `report` | — | `pipeline_report.txt` |

---

## 🏷️ Sample Name in the VCF

Each caller writes its own sample name (Clair3 and Medaka `SAMPLE`, bcftools the BAM file name). After calling, `bcftools reheader` renames the sample column to `sample_name`, or to the run id when it is empty. Only the `#CHROM` header line changes. A VCF without exactly one sample column is left untouched.

---

## ✅ Variant Filter (PASS / LowQual)

Every call is labelled `PASS` or `LowQual` in the VCF `FILTER` column. Nothing is removed: the published VCF, annotation and report keep every call, but **only `PASS` calls go into the bcftools consensus**.

| Caller | PASS rule |
|---|---|
| `clair3` | Clair3's own labels (kept as written) |
| `medaka` | Medaka's own labels (it marks its calls `PASS`) |
| `bcftools` | `QUAL >= 20` (fixed), applied with `bcftools filter -s LowQual` |

The Medaka consensus is built directly from the reads, so the labels are there for review and do not shape it. The report's `Variant filter` line says which applies:

| Caller | Consensus | Note |
|---|---|---|
| bcftools | bcftools | `PASS = QUAL >= 20; only PASS used in consensus` |
| clair3 | bcftools | `clair3's own PASS/LowQual labels; only PASS with AF >= 0.5 used in consensus` |
| medaka | bcftools | `medaka's own PASS/LowQual labels; only PASS used in consensus` |
| bcftools | medaka | `PASS = QUAL >= 20; labels for review, Medaka builds the consensus from the reads` |
| clair3 / medaka | medaka | `clair3's own PASS/LowQual labels; for review, Medaka builds the consensus from the reads` |

The report also shows `X called, Y PASS`.

### Clair3 + bcftools consensus: minimum allele frequency

Clair3 runs with `--haploid_precise`, which writes every call as `GT 1`, and it labels most calls `PASS` -- including 1-bp homopolymer indels seen in only 8–20% of reads (typical ONT errors). Applying those puts false frameshifts into the consensus. So with Clair3 the bcftools consensus applies a `PASS` call only if `FMT/AF >= consensus.min_af` (default **0.5**). The skipped calls stay in the published VCF; their count is the `consensus_low_af_skipped` metric. `min_af = 0` turns this off. Other callers are unchanged.

Example (barcode15, Clair3): 178 PASS, of which 26 have AF < 0.5 (24 indels) and are no longer applied.

Example (barcode15): Clair3 178 PASS / 9 LowQual; bcftools 288 PASS / 53 LowQual; Medaka 211 PASS.

---

## 🧬 Consensus Low-Depth Masking

Without masking, positions with few or no reads silently copy the reference base, so the consensus looks complete where nothing was observed. Positions with depth below `consensus.min_depth` (default **20**) are written as **`N`**.

| Consensus tool | How it masks | Depth counted from |
|---|---|---|
| `bcftools` | `samtools depth -aa -J -d 0` → `low_depth_mask.bed` → `bcftools consensus -m` | all reads |
| `medaka` | `medaka sequence --min_depth <n> --fill_char N` | reads with MAPQ ≥ 1 (Medaka's own rule) |

Both mask **while** building the sequence, in reference coordinates, so an upstream insertion or deletion cannot shift the `N` onto the wrong bases. Without `--fill_char N`, Medaka would fill low-depth sites with reference bases instead.

**The two tools can differ at the genome ends.** LSDV has identical inverted terminal repeats (~2.4 kb) at both ends. Reads from them map equally well to either end and get MAPQ 0. Medaka ignores those reads and masks more there; bcftools counts them. Example (barcode15, depth < 20):

| Consensus tool | Positions masked | Completeness |
|---|---|---|
| bcftools | 3,100 | 97.94 % |
| medaka | 4,642 | 96.92 % |

Variants that fall inside a masked region are not applied (the position becomes `N`). `min_depth = 0` turns off `N` masking. The bcftools consensus still uses PASS calls only, so it can differ from versions before 1.4.0; the Medaka consensus is the same as before.

The report shows the rule and count:

| Consensus tool | Report line |
|---|---|
| bcftools | `Low-depth mask : N = depth < 20 reads (3100 positions masked)` (positions in the mask) |
| medaka | `Low-depth mask : N = depth < 20 reads, counted by Medaka (4642 N in consensus)` (every `N` in the output, including gaps with no coverage) |

---

## ⚙️ Key Parameters

| Parameter | Default | Description |
|---|---|---|
| `sample_name` | `""` | Sample name written to the VCF; empty = run id |
| `variant.tool` | `clair3` | `clair3`, `medaka` or `bcftools` |
| `consensus.tool` | `bcftools` | `bcftools` or `medaka` |
| `consensus.min_depth` | `20` | Positions with depth below this are masked with `N`; `0` = off |
| `consensus.min_af` | `0.5` | Clair3 + bcftools consensus: apply a PASS call only if `FMT/AF` ≥ this; `0` = off |
| `primer.enabled` | `false` | Trim primers (needs the primer file for the chosen tool) |
| `qc.tool` | `nanoplot` | `nanoplot` or `fastp` |

The full list is in `params_schema` in [`pipeline.py`](pipeline.py) (`make params PIPELINE=ont-lsdv`).

---

## 🚀 Local Test

```bash
make smoke PIPELINE=ont-lsdv INPUT=data/barcode15.fastq.gz \
  ARGS="--run-id test-ont --param consensus.min_depth=20 --param sample_name=BC15"
```

---

## 📝 Changelog

| Version | Change |
|---|---|
| `1.4.2` | Clair3 + bcftools consensus applies only PASS calls with `FMT/AF >= consensus.min_af` (default 0.5), so low-support ONT indels no longer enter the consensus. |
| `1.4.1` | Report wording: the filter note depends on the consensus tool; the Medaka mask count is reported as `N in consensus`. Unit tests for the filter and mask. |
| `1.4.0` | Low-depth `N` masking in the consensus (`consensus.min_depth`, default 20) for both bcftools and Medaka. PASS/LowQual labels for every call (bcftools: `QUAL >= 20`); only PASS calls enter the bcftools consensus. |
| `1.3.0` | `sample_name` written to the VCF sample column. |
