import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import cast

import numpy as np
import pytest
import torch

from fraud_ml.bundle import load_bundle
from fraud_ml.experiment import (
    ExperimentConfig,
    evaluate_experiment,
    frozen_thresholds,
    generate_experiment,
    train_experiment,
)


@pytest.mark.integration
def test_real_training_freeze_evaluation_and_trusted_reload(tmp_path: Path) -> None:
    data, run, reports = (tmp_path / n for n in ("data", "run", "reports"))
    generate_experiment(data, ExperimentConfig(samples=6000, minimum_positives=10, epochs=3))
    parts = json.loads((data / "partitions.json").read_text())
    assert len(parts["test"]) == 900
    assert "probability" not in (data / "observations.csv").read_text().splitlines()[0]
    train_experiment(data, run)
    frozen = (run / "decision.json").read_bytes()
    old_threads = torch.get_num_threads()
    torch.set_num_threads(2)
    try:
        report = evaluate_experiment(data, run, reports)
    finally:
        torch.set_num_threads(old_threads)
    environment = cast(dict[str, dict[str, object]], report["environment"])
    assert environment["training"]["torch_threads"] == old_threads
    assert environment["evaluation"]["torch_threads"] == 2
    assert isinstance(report["candidates"], dict)
    assert set(cast(dict[str, object], report["candidates"])) == {
        "logistic",
        "torch",
        "prior",
        "generator",
    }
    support = cast(dict[str, dict[str, int | float]], report["partition_support"])
    assert support["train"]["samples"] == 4200
    assert support["validation"]["samples"] == support["test"]["samples"] == 900
    assert sum(int(v["samples"]) for v in support.values()) == 6000
    assert all(v["positives"] >= 10 for v in support.values())
    assert all(0 < v["prevalence"] < 1 for v in support.values())
    currencies = cast(dict[str, dict[str, int | float]], report["prevalence_by_currency"])
    assert all(v["prevalence"] == v["positives"] / v["samples"] for v in currencies.values())
    assert (run / "decision.json").read_bytes() == frozen
    assert (reports / "pr.png").stat().st_size > 100
    assert (reports / "calibration.png").stat().st_size > 100
    model = load_bundle(run / "bundle")
    rows = [{"amount_minor": 1000, "currency": "EUR"}, {"amount_minor": 15000, "currency": "JPY"}]
    np.testing.assert_allclose(
        model.predict(rows), load_bundle(run / "bundle").predict(rows), atol=1e-6
    )
    assert np.isfinite(model.predict(rows)).all()
    decision_path = run / "decision.json"
    changed = json.loads(frozen)
    selected = changed["selected"]
    changed["thresholds"][selected] = 0.0 if changed["thresholds"][selected] != 0.0 else 1.0
    decision_path.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="differs from"):
        evaluate_experiment(data, run, tmp_path / "different-threshold")
    del changed["thresholds"][selected]
    decision_path.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="Missing or invalid frozen threshold"):
        evaluate_experiment(data, run, tmp_path / "missing-threshold")
    decision_path.write_bytes(frozen)
    blob = run / "bundle" / "preprocessor.joblib"
    blob.write_bytes(blob.read_bytes() + b"corrupt")
    with pytest.raises(ValueError, match="integrity"):
        load_bundle(run / "bundle")
    invalid_report = tmp_path / "corrupted-bundle"
    with pytest.raises(ValueError, match="integrity"):
        evaluate_experiment(data, run, invalid_report)
    assert not invalid_report.exists()


@pytest.mark.integration
def test_generate_cli_and_no_accidental_overwrite(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"samples": 6000, "minimum_positives": 10, "epochs": 1}))
    cmd = [
        sys.executable,
        "-m",
        "fraud_ml",
        "generate",
        "--config",
        str(config),
        "--data-dir",
        str(tmp_path / "data"),
    ]
    first = subprocess.run(cmd, text=True, capture_output=True, check=False)
    assert first.returncode == 0, first.stderr
    again = subprocess.run(cmd, text=True, capture_output=True, check=False)
    assert again.returncode != 0


@pytest.mark.integration
def test_readme_reproduction_preserves_committed_evidence(tmp_path: Path) -> None:
    project = Path(__file__).resolve().parents[2]
    config = tmp_path / "configs" / "experiment.json"
    config.parent.mkdir()
    shutil.copyfile(project / "configs" / "smoke.json", config)
    published = tmp_path / "docs" / "results" / "M1" / "REPORT.md"
    published.parent.mkdir(parents=True)
    published.write_text("Published evaluation evidence")
    phases = ("generate", "train", "evaluate")
    commands = [
        shlex.split(line)[4:]
        for line in (project / "README.md").read_text().splitlines()
        if line.startswith(tuple(f"uv run --frozen fraud-ml {phase} " for phase in phases))
    ]
    assert tuple(args[0] for args in commands) == phases
    for args in commands:
        completed = subprocess.run(
            [sys.executable, "-m", "fraud_ml", *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
    assert published.read_text() == "Published evaluation evidence"
    report_dir = tmp_path / commands[-1][commands[-1].index("--report-dir") + 1]
    assert all((report_dir / path).is_file() for path in ("REPORT.md", "metrics.json", "pr.png"))


def test_bundle_requires_trusted_well_formed_manifest(tmp_path: Path) -> None:
    (tmp_path / "manifest.json").write_text(json.dumps({"files": {"../escape.joblib": "x"}}))
    with pytest.raises(ValueError):
        load_bundle(tmp_path)


@pytest.mark.integration
def test_export_must_match_in_memory_torch_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import torch

    from fraud_ml.networks import MLP

    def wrong_checkpoint(*args: object, **kwargs: object) -> dict[str, torch.Tensor]:
        return {k: torch.zeros_like(v) for k, v in MLP().state_dict().items()}

    data = tmp_path / "data"
    generate_experiment(data, ExperimentConfig(samples=6000, minimum_positives=10, epochs=2))
    monkeypatch.setattr(torch, "load", wrong_checkpoint)
    with pytest.raises(ValueError, match="parity"):
        train_experiment(data, tmp_path / "run")


def test_nonselected_threshold_matches_frozen_validation(tmp_path: Path) -> None:
    decision = {
        "selected": "logistic",
        "eligible": False,
        "thresholds": {"logistic": 0.1, "torch": 0.99},
        "validation": {"logistic": {"threshold": 0.1}, "torch": {"threshold": 0.2}},
    }
    with pytest.raises(ValueError, match="differs from frozen validation"):
        frozen_thresholds(decision, tmp_path)


def test_ineligible_decision_rejects_an_existing_bundle(tmp_path: Path) -> None:
    decision = {
        "selected": "logistic",
        "eligible": False,
        "thresholds": {"logistic": 0.1, "torch": 0.2},
        "validation": {"logistic": {"threshold": 0.1}, "torch": {"threshold": 0.2}},
    }
    (tmp_path / "bundle").mkdir()
    with pytest.raises(ValueError, match="Unexpected serving bundle"):
        frozen_thresholds(decision, tmp_path)
