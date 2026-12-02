"""External data routing and transaction-safe disposable build lifecycle."""

from pathlib import Path

import h3
import pyarrow as pa
import pytest

from seascape.core.config.storage import data_root, outside_toolkit
from seascape.domain_parquets import AreaTables, list_areas, output_root, write_areas
from seascape.workflow import DomainBuildStage, run_domain_layer_build


def table():
    return pa.table(
        {
            "H3_INDEX": [h3.latlng_to_cell(48, -123, 6)],
            "H3_RESOLUTION": [6],
            "depth_m": [2.0],
        }
    )


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setenv("SEASCAPE_WORKSPACE", str(root))
    monkeypatch.delenv("SEASCAPE_DATA_ROOT", raising=False)
    monkeypatch.delenv("SEASCAPE_ENV_FILE", raising=False)
    (root / ".env").write_text("SEASCAPE_DATA_ROOT=../Data/Seascape\n")
    (root / "config.yaml").write_text("{}\n")
    return root


def test_dotenv_storage_and_process_precedence(workspace, monkeypatch):
    assert output_root() == workspace.parent / "Data/Seascape"
    monkeypatch.setenv("SEASCAPE_DATA_ROOT", "../other")
    assert data_root() == workspace.parent / "other"
    assert not (workspace.parent / "other").exists()


def test_checkout_destination_rejected(workspace):
    (workspace / "src/seascape").mkdir(parents=True)
    (workspace / "pyproject.toml").write_text('[project]\nname="toolkit-seascape"\n')
    with pytest.raises(ValueError, match="outside the toolkit"):
        outside_toolkit(workspace / "data/raw/new")
    with pytest.raises(ValueError, match="outside the toolkit"):
        write_areas({"depth": AreaTables(table())}, output=workspace / "Data/Seascape")


def test_config_routes_new_raw_and_outputs_but_preserves_retained_inputs(workspace):
    from seascape.core.config.data import load_data_config
    from seascape.workflow import _prepare_candidate_config

    retained = workspace / "data/raw/retained"
    retained.parent.mkdir(parents=True)
    retained.write_text("unique source")
    config = workspace / "config.yaml"
    config.write_text(
        "source: data/raw/new\nretained: data/raw/retained\noutput_path: data/processed/result\n"
    )
    direct = load_data_config(config)
    assert direct["source"] == str(data_root() / "tmp/manual/data/raw/new")
    assert direct["retained"] == str(retained)
    candidate = data_root() / "tmp/build"
    path = _prepare_candidate_config(
        config, canonical_root=workspace, candidate_root=candidate
    )
    rendered = load_data_config(path)
    assert rendered["source"] == str(candidate / "data/raw/new")
    assert rendered["output_path"] == str(candidate / "data/processed/result")
    assert rendered["retained"] == str(retained)


def stages(*, fail=False):
    def produce(ctx):
        raw = ctx.candidate_root / "data/raw/source"
        raw.parent.mkdir(parents=True)
        raw.write_text("temporary acquisition")
        if fail:
            raise RuntimeError("fixture producer failure")

    def publish(ctx):
        write_areas({"depth": AreaTables(table())})

    return [
        DomainBuildStage("produce", "fixture", produce),
        DomainBuildStage(
            "seascape-parquets",
            "publish",
            publish,
            dependencies=("produce",),
            terminal_action=True,
        ),
    ]


def test_success_cleans_owned_build_and_keeps_external_inputs(workspace):
    source = data_root() / "raw/user-supplied"
    source.parent.mkdir(parents=True)
    source.write_text("retain")
    results = run_domain_layer_build(
        config_path="config.yaml", stage_definitions=stages()
    )
    assert all(r.status == "complete" for r in results)
    assert not (data_root() / "tmp/build").exists()
    assert source.read_text() == "retain"
    assert list_areas() == ("depth",)
    assert not (workspace / "data").exists()


def test_failed_and_unowned_builds_are_preserved(workspace):
    with pytest.raises(RuntimeError, match="producer failure"):
        run_domain_layer_build(
            config_path="config.yaml", stage_definitions=stages(fail=True)
        )
    candidate = data_root() / "tmp/build"
    assert (candidate / "data/raw/source").read_text() == "temporary acquisition"
    (candidate / ".seascape-owner.json").write_text("{}")
    with pytest.raises(ValueError, match="not owned"):
        run_domain_layer_build(config_path="config.yaml", stage_definitions=stages())
    assert (candidate / "data/raw/source").exists()


def test_publication_preserves_live_scratch_and_rolls_back_retirement(
    workspace, monkeypatch
):
    import seascape.core.artifacts.publication as publication

    root = data_root()
    write_areas({"depth": AreaTables(table()), "other": AreaTables(table())})
    scratch = root / "tmp/live"
    scratch.mkdir(parents=True)
    (scratch / "payload").write_text("active")
    inode = scratch.stat().st_ino
    before = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
    original = publication.os.replace

    def fail_catalog(src, dest):
        if Path(dest) == root / "catalog.json" and "backups" not in Path(src).parts:
            raise OSError("injected catalog promotion failure")
        return original(src, dest)

    monkeypatch.setattr(publication.os, "replace", fail_catalog)
    with pytest.raises(OSError, match="injected"):
        write_areas({"depth": AreaTables(table())}, retire_areas=("other",))
    assert {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()} == before
    assert scratch.stat().st_ino == inode
    monkeypatch.setattr(publication.os, "replace", original)
    write_areas({"depth": AreaTables(table())}, retire_areas=("other",))
    assert list_areas() == ("depth",)
    assert scratch.stat().st_ino == inode
    assert (scratch / "payload").read_text() == "active"
    assert not (root / "other-r6-static.parquet").exists()


def test_dry_run_and_concurrent_build_do_not_claim_or_remove_work(workspace):
    import fcntl

    run_domain_layer_build(
        config_path="config.yaml", stage_definitions=stages(), dry_run=True
    )
    assert not data_root().exists()
    temporary = data_root() / "tmp"
    temporary.mkdir(parents=True)
    with (temporary / ".build.lock").open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="already active"):
            run_domain_layer_build(
                config_path="config.yaml", stage_definitions=stages()
            )
    assert not (temporary / "build").exists()


@pytest.mark.parametrize(
    "name", ["catalog.json", "depth-r6-static.parquet", "tmp", "raw"]
)
def test_publication_rejects_symlink_targets_without_touching_external_files(
    workspace, name
):
    root = data_root()
    write_areas({"depth": AreaTables(table())})
    target = workspace.parent / "external"
    link = root / name
    if link.exists():
        link.replace(target)
        original = target.read_bytes()
    else:
        target.mkdir()
        original = None
    link.symlink_to(target, target_is_directory=target.is_dir())
    with pytest.raises(ValueError):
        write_areas({"depth": AreaTables(table())})
    assert target.exists()
    if original is not None:
        assert target.read_bytes() == original


def test_secondary_acquisition_config_uses_active_candidate(workspace):
    from seascape.core.config.data import load_data_config
    from seascape.workflow import _candidate_environment

    config = workspace / "secondary.yaml"
    config.write_text("raw_dir: data/raw/new-provider\n")
    candidate = data_root() / "tmp/build"
    with _candidate_environment(candidate):
        assert load_data_config(config)["raw_dir"] == str(
            candidate / "data/raw/new-provider"
        )


@pytest.mark.parametrize("candidate", [False, True])
def test_habitat_download_uses_writable_root_with_retained_raw_directory(
    tmp_path, monkeypatch, candidate
):
    from seascape.utils.habitat_acquisition import download_habitat_sources

    workspace = tmp_path / "checkout"
    raw = workspace / "data/raw/kelp"
    raw.mkdir(parents=True)
    (workspace / "src/seascape").mkdir(parents=True)
    (workspace / "pyproject.toml").touch()
    retained = raw / "retained.csv"
    retained.write_text("retained")
    monkeypatch.setenv("SEASCAPE_WORKSPACE", str(workspace))
    monkeypatch.setenv("SEASCAPE_DATA_ROOT", str(tmp_path / "delivery"))
    working = tmp_path / "delivery/tmp/manual"
    if candidate:
        working = tmp_path / "candidate"
        monkeypatch.setenv("SEASCAPE_CANDIDATE_ROOT", str(working))
    config = workspace / "settings.yaml"
    config.write_text(
        "kelp:\n  bbox: {min_lon: -124, min_lat: 48, max_lon: -122, max_lat: 49}\n"
        "  download:\n    raw_dir: data/raw/kelp\n    sources: {fixture: {enabled: false}}\n"
    )
    _, manifest = download_habitat_sources("kelp", config)
    assert manifest == working / "data/raw/kelp/download_manifest.json"
    assert manifest.is_file()
    assert list(raw.iterdir()) == [retained]
