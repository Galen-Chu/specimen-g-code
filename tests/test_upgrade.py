"""Specimen upgrade (Phase 5): the v1->v2 diff report and numeric drift."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from specimen import prepare
from specimen.__main__ import main
from specimen.catalog import load
from specimen.hashing import sha256_bytes
from specimen.manifest import ColumnSpec, Input, Manifest, Output, Splits, TableContract
from specimen.upgrade import ColumnStats, diff_specimens

FIXTURES = Path(__file__).parent / "fixtures"


def _seal_demo(seed: int, out: Path, version: int = 1) -> Path:
    from specimen import load_raw
    from specimen.recipes import REGISTRY

    prepare("demo_vitals", seed, load_raw(FIXTURES, REGISTRY["demo_vitals"].inputs), out, version=version)
    return out


def test_diff_of_identical_versions_reports_sameness(tmp_path: Path) -> None:
    a = _seal_demo(7, tmp_path / "v1")
    b = _seal_demo(7, tmp_path / "v2-same")
    report = diff_specimens(a, b)
    assert "module specimen.recipes.demo_vitals (same)" in report
    assert "steps (same)" in report
    assert "identical bytes" in report
    assert "shift 0.00σ" in report  # same data -> zero mean shift on every column


def test_diff_deterministic(tmp_path: Path) -> None:
    a = _seal_demo(7, tmp_path / "v1a")
    b = _seal_demo(8, tmp_path / "v2a")
    c = _seal_demo(7, tmp_path / "v1b")
    d = _seal_demo(8, tmp_path / "v2b")
    assert diff_specimens(a, b) == diff_specimens(c, d)


def test_diff_flags_version_seed_and_drift(tmp_path: Path) -> None:
    a = _seal_demo(7, tmp_path / "v1")
    b = _seal_demo(8, tmp_path / "v2", version=2)
    report = diff_specimens(a, b)
    assert "demo-vitals-s7 v1 -> v2" in report
    assert "seed 7 -> 8" in report
    assert "[daily]" in report  # the drift block names the shared table
    assert "shift" in report  # and reports a normalized mean shift


def _hand_manifest(name: str, version: int, rows: int, close: str) -> tuple[Manifest, str]:
    table = "date,symbol,close\n" + "".join(
        f"2026-01-{d:02d},X,{v}\n" for d, v in zip(range(1, rows + 1), close.split(","), strict=False)
    )
    columns = (
        ColumnSpec("close", "float", availability_lag_days=0.0),
        ColumnSpec("date", "date"),
        ColumnSpec("symbol", "string"),
    )
    manifest = Manifest(
        name=name,
        version=version,
        seed=0,
        recipe_module="specimen.recipes.demo_vitals",
        recipe_steps=("synthetic",),
        recipe_source_sha256="a" * 64,
        inputs=(Input(path="raw.csv", sha256="b" * 64),),
        outputs=(
            Output(name="daily", grain="daily", file="daily.csv", sha256=sha256_bytes(table.encode()), rows=rows),
        ),
        contracts=(TableContract(name="daily", grain="daily", key=("date", "symbol"), columns=columns),),
        splits=Splits(method="time-ordered", train_end="2026-01-02", valid_end="2026-01-03"),
    )
    return manifest, table


def test_column_stats_matches_math() -> None:
    stats = ColumnStats.of([1.0, 2.0, 3.0, 4.0])
    assert stats.n == 4
    assert stats.mean == 2.5
    assert stats.lo == 1.0 and stats.hi == 4.0
    assert stats.p50 == 2.5
    assert abs(stats.std - 1.118033988749895) < 1e-12


def test_drift_detects_mean_shift_and_new_columns(tmp_path: Path) -> None:
    old_m, old_table = _hand_manifest("hand", 1, 4, "10,10,10,10")
    new_m, new_table = _hand_manifest("hand", 2, 4, "20,20,20,20")
    # v2 gains a declared column the diff must surface
    new_m = dataclasses.replace(
        new_m,
        contracts=(
            dataclasses.replace(
                new_m.contracts[0],
                columns=new_m.contracts[0].columns + (ColumnSpec("volume", "int", availability_lag_days=0.0),),
            ),
        ),
    )
    for manifest, table, directory in ((old_m, old_table, "v1"), (new_m, new_table, "v2")):
        d = tmp_path / directory
        d.mkdir()
        (d / "daily.csv").write_text(table, encoding="utf-8", newline="\n")
        from specimen.manifest import write_manifest

        write_manifest(manifest, d / "manifest.toml")
    report = diff_specimens(tmp_path / "v1", tmp_path / "v2")
    assert "+column volume (int)" in report
    assert "mean 10->20" in report


def test_cli_diff_writes_report(tmp_path: Path) -> None:
    a = _seal_demo(7, tmp_path / "v1")
    b = _seal_demo(8, tmp_path / "v2")
    out = tmp_path / "report.txt"
    assert main(["diff", str(a), str(b), "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "upgrade diff" in text
    assert main(["diff", str(a), str(b)]) == 0  # stdout path


def test_diff_handles_a_renamed_specimen_without_crashing(tmp_path: Path) -> None:
    a = _seal_demo(7, tmp_path / "v1")
    b = _seal_demo(8, tmp_path / "other")
    from specimen.manifest import write_manifest

    write_manifest(dataclasses.replace(load(b), name="different-name"), b / "manifest.toml")
    report = diff_specimens(a, b)  # a hand rename is not the sanctioned path, but diff must not crash
    assert "upgrade diff:" in report and "seed 7 -> 8" in report
