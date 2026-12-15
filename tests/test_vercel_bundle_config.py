from pathlib import Path


def test_vercel_bundle_excludes_only_remote_state_heavy_and_repository_only_paths():
    patterns = {
        line.strip()
        for line in Path(".vercelignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert "market_data.json" in patterns
    assert {
        "positions.json", "real_trade_state.json", "real_buy_signal_state.json",
        "v30_execution_state.json", "v25_learner_state.json",
        "v30_optimizer_trades.json", "v25_shadow_learning_v2.json",
        "strategy_lab/*.json", "strategy_lab/paper_paths/",
    } <= patterns
    assert {".github/", "docs/", "scripts/", "tests/"} <= patterns
    api_entry = Path("api/index.py").read_text(encoding="utf-8")
    assert 'os.environ["SDA_REMOTE_STATE"] = "1"' in api_entry


def test_vercel_deploy_concurrency_is_scoped_to_eligible_main_jobs():
    workflow = Path(".github/workflows/vercel_code_deploy.yml").read_text(encoding="utf-8")
    # Workflow-level concurrency lets even a skipped PR workflow_run cancel
    # an active production deployment. Scope serialization to the deploy job.
    assert "\nconcurrency:\n" not in workflow
    assert (
        "\n    concurrency:\n"
        "      group: vercel-code-deploy\n"
        "      cancel-in-progress: false\n"
    ) in workflow


def test_vercel_python_version_matches_project_runtime():
    assert Path(".python-version").read_text(encoding="utf-8").strip() == "3.12"
