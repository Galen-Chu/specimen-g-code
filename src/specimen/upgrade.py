"""Specimen upgrade: the v1 -> v2 diff report and drift detection (Phase 5).

DESIGN section 2's immutability rule says a change means a new version
"plus a diff report" - until now that report was a promise. ``diff_specimens``
produces it deterministically: identity, recipe identity (code drift is
already verify's job; here it is *reported* for the upgrade record), input
set changes, output/contract evolution, splits, and a per-column numeric
drift table between the two sealed versions.

Drift statistics are computed only over columns the two versions share and
declared float/int in BOTH contracts (key and string columns are identity,
not distribution). Rows are read directly from each specimen's CSVs.
Floats format through the project idiom so the same pair of specimens
always diffs to the same bytes.
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path

from .manifest import Manifest, parse_manifest

_NUMERIC = frozenset({"float", "int"})


def _fmt(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.6g}"


@dataclass(frozen=True)
class ColumnStats:
    """Deterministic summary of one numeric column."""

    n: int
    mean: float
    std: float
    lo: float
    hi: float
    p50: float

    @classmethod
    def of(cls, values: list[float]) -> ColumnStats:
        ordered = sorted(values)
        n = len(ordered)
        mean = sum(ordered) / n
        var = sum((v - mean) ** 2 for v in ordered) / n
        return cls(
            n=n,
            mean=mean,
            std=math.sqrt(var),
            lo=ordered[0],
            hi=ordered[-1],
            p50=ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2,
        )


def _numeric_columns(manifest: Manifest, table: str) -> dict[str, bool]:
    contract = manifest.contract_of.get(table)
    if contract is None:
        return {}
    return {c.name: c.type in _NUMERIC for c in contract.columns if c.name not in contract.key}


def _read_numeric(dirpath: Path, filename: str, wanted: dict[str, bool]) -> dict[str, list[float]]:
    columns: dict[str, list[float]] = {}
    with (dirpath / filename).open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            for name, numeric in wanted.items():
                if not numeric:
                    continue
                value = row.get(name, "")
                if value == "":
                    continue
                columns.setdefault(name, []).append(float(value))
    return columns


def _drift_block(old_dir: Path, new_dir: Path, old: Manifest, new: Manifest) -> list[str]:
    lines: list[str] = []
    for table in sorted({o.name for o in old.outputs} & {o.name for o in new.outputs}):
        old_out = next(o for o in old.outputs if o.name == table)
        new_out = next(o for o in new.outputs if o.name == table)
        wanted_old = _numeric_columns(old, table)
        wanted_new = _numeric_columns(new, table)
        shared = [c for c in sorted(set(wanted_old) & set(wanted_new)) if wanted_old[c] and wanted_new[c]]
        if not shared:
            continue
        lines.append(f"  [{table}] rows {old_out.rows} -> {new_out.rows}")
        old_cols = _read_numeric(old_dir, old_out.file, {c: True for c in shared})
        new_cols = _read_numeric(new_dir, new_out.file, {c: True for c in shared})
        for name in shared:
            a, b = old_cols.get(name, []), new_cols.get(name, [])
            if not a or not b:
                lines.append(f"    {name}: no comparable values ({len(a)} vs {len(b)} rows)")
                continue
            sa, sb = ColumnStats.of(a), ColumnStats.of(b)
            shift = abs(sb.mean - sa.mean) / (abs(sa.std) or 1e-12)
            lines.append(
                f"    {name}: n {sa.n}->{sb.n}  mean {_fmt(sa.mean)}->{_fmt(sb.mean)} "
                f"(shift {shift:.2f}σ)  std {_fmt(sa.std)}->{_fmt(sb.std)}  "
                f"range [{_fmt(sa.lo)}, {_fmt(sa.hi)}]->[{_fmt(sb.lo)}, {_fmt(sb.hi)}] "
                f"p50 {_fmt(sa.p50)}->{_fmt(sb.p50)}"
            )
    return lines


def diff_specimens(old_dir: str | Path, new_dir: str | Path) -> str:
    """Deterministic upgrade diff between two sealed specimen versions."""
    old_dir, new_dir = Path(old_dir), Path(new_dir)
    old, new = (
        parse_manifest((old_dir / "manifest.toml").read_text(encoding="utf-8")),
        parse_manifest((new_dir / "manifest.toml").read_text(encoding="utf-8")),
    )
    lines: list[str] = [
        f"upgrade diff: {old.name} v{old.version} -> v{new.version}",
        f"  seed {old.seed} -> {new.seed}",
        "",
    ]

    # Recipe identity
    lines.append("recipe:")
    if old.recipe_module != new.recipe_module:
        lines.append(f"  module {old.recipe_module} -> {new.recipe_module}")
    else:
        lines.append(f"  module {old.recipe_module} (same)")
    lines.append(
        f"  source {old.recipe_source_sha256[:12]}… -> {new.recipe_source_sha256[:12]}…"
        + ("" if old.recipe_source_sha256 == new.recipe_source_sha256 else "  [code changed]")
    )
    steps_old, steps_new = list(old.recipe_steps), list(new.recipe_steps)
    if steps_old != steps_new:
        added = [s for s in steps_new if s not in steps_old]
        dropped = [s for s in steps_old if s not in steps_new]
        lines.append(f"  steps +{added} -{dropped}" if added or dropped else "  steps reordered")
    else:
        lines.append("  steps (same)")

    # Inputs
    old_inputs = {i.path: i.sha256 for i in old.inputs}
    new_inputs = {i.path: i.sha256 for i in new.inputs}
    lines.append("")
    lines.append(
        f"inputs: {len(old_inputs)} -> {len(new_inputs)}  "
        f"(+{len(set(new_inputs) - set(old_inputs))} added, "
        f"-{len(set(old_inputs) - set(new_inputs))} removed, "
        f"{sum(1 for p in set(old_inputs) & set(new_inputs) if old_inputs[p] != new_inputs[p])} re-fetched)"
    )
    for path in sorted(set(new_inputs) - set(old_inputs)):
        lines.append(f"  + {path}")
    for path in sorted(set(old_inputs) - set(new_inputs)):
        lines.append(f"  - {path}")

    # Outputs & contracts
    lines.append("")
    lines.append("outputs:")
    old_outputs = {o.name: o for o in old.outputs}
    new_outputs = {o.name: o for o in new.outputs}
    for name in sorted(set(old_outputs) | set(new_outputs)):
        if name not in new_outputs:
            lines.append(f"  - {name} (removed)")
            continue
        if name not in old_outputs:
            lines.append(f"  + {name} (new table, {new_outputs[name].rows} rows)")
            continue
        a, b = old_outputs[name], new_outputs[name]
        note = "hash changed" if a.sha256 != b.sha256 else "identical bytes"
        lines.append(f"  {name}: rows {a.rows} -> {b.rows}  [{note}]")
    old_contracts = {c.name: c for c in old.contracts}
    new_contracts = {c.name: c for c in new.contracts}
    for name in sorted(set(old_contracts) & set(new_contracts)):
        ca, cb = old_contracts[name], new_contracts[name]
        cols_a = {c.name: c for c in ca.columns}
        cols_b = {c.name: c for c in cb.columns}
        added = sorted(set(cols_b) - set(cols_a))
        dropped = sorted(set(cols_a) - set(cols_b))
        changed = sorted(
            n
            for n in set(cols_a) & set(cols_b)
            if (cols_a[n].type, cols_a[n].availability_lag_days) != (cols_b[n].type, cols_b[n].availability_lag_days)
        )
        for n in added:
            lines.append(f"    {name} +column {n} ({cols_b[n].type})")
        for n in dropped:
            lines.append(f"    {name} -column {n}")
        for n in changed:
            lines.append(
                f"    {name} ~column {n}: {cols_a[n].type}"
                f"/lag={cols_a[n].availability_lag_days} -> {cols_b[n].type}/lag={cols_b[n].availability_lag_days}"
            )

    # Splits
    lines.append("")
    lines.append(
        f"splits: {old.splits.method} {old.splits.train_end}/{old.splits.valid_end} -> "
        f"{new.splits.method} {new.splits.train_end}/{new.splits.valid_end}"
    )
    lines.append(f"assays: {len(old.assays)} -> {len(new.assays)} records")

    # Numeric drift
    lines.append("")
    lines.append("drift (shared numeric columns):")
    drift = _drift_block(old_dir, new_dir, old, new)
    lines.extend(drift if drift else ["  (none)"])
    return "\n".join(lines) + "\n"


__all__ = ["ColumnStats", "diff_specimens"]
