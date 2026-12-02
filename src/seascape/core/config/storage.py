"""External delivery and disposable working paths; configuration stays in the workspace."""

import os
from pathlib import Path

from .environment import environment_values
from .paths import project_root


def outside_toolkit(path: Path) -> Path:
    """Reject generated data inside a source checkout, including resolved symlinks."""
    path = path.expanduser().resolve()
    for root in (*Path(__file__).resolve().parents, *path.parents):
        if (root / "src/seascape").is_dir() and (root / "pyproject.toml").is_file():
            if path.is_relative_to(root):
                raise ValueError(
                    "Generated data must be outside the toolkit checkout; set SEASCAPE_DATA_ROOT"
                )
    return path


def data_root(workspace: Path | None = None) -> Path:
    root = workspace or project_root()
    selected = environment_values(root).get("SEASCAPE_DATA_ROOT")
    return outside_toolkit(
        root / Path(selected).expanduser() if selected else root / "Data/Seascape"
    )


def route_data_paths(value, *, workspace: Path | None = None):
    """Route conventional producer paths when external storage is configured.

    Existing raw inputs remain references. Absolute custom paths remain explicit.
    Candidate snapshots already contain absolute paths and are left intact.
    """
    candidate = os.environ.get("SEASCAPE_CANDIDATE_ROOT")
    if not candidate and not environment_values().get("SEASCAPE_DATA_ROOT"):
        return value
    root = workspace or project_root()
    manual = (
        outside_toolkit(Path(candidate))
        if candidate
        else data_root(root) / "tmp/manual"
    )

    def visit(item, key=None):
        if isinstance(item, dict):
            return {name: visit(child, name) for name, child in item.items()}
        if isinstance(item, list):
            return [visit(child) for child in item]
        if isinstance(item, str) and not Path(item).is_absolute():
            if (
                key != "raw_dir"
                and item.startswith("data/raw/")
                and (root / item).exists()
            ):
                return str((root / item).resolve())
            if item.startswith(("data/", "outputs/")) or item in {
                "config/feature_catalog.yaml",
                "config/feature_eligibility.yaml",
                "docs/products.md",
            }:
                return str(manual / item)
        return item

    return visit(value)


def managed_build(function):
    """Own and lock only the default disposable build, retaining failed runs."""
    from functools import wraps

    @wraps(function)
    def run(*args, **kwargs):
        if kwargs.get("dry_run") or kwargs.get("candidate_root") is not None:
            return function(*args, **kwargs)
        import fcntl
        import json

        from seascape.study import require_study_execution

        require_study_execution()
        temporary = data_root() / "tmp"
        if temporary.is_symlink():
            raise ValueError("Seascape tmp must be a local directory")
        temporary.mkdir(parents=True, exist_ok=True)
        with (temporary / ".build.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Seascape default build is already active") from exc
            candidate = temporary / "build"
            marker = candidate / ".seascape-owner.json"
            ownership = {
                "owner": "seascape-default-build-v1",
                "path": str(candidate.resolve()),
                "cleanup": "after validated publication only",
            }
            if candidate.is_symlink():
                raise ValueError("Seascape build must be a local directory")
            if candidate.exists():
                if (
                    marker.is_symlink()
                    or not marker.is_file()
                    or json.loads(marker.read_text()) != ownership
                ):
                    raise ValueError(
                        "Default build directory is not owned by Seascape; preserved"
                    )
            else:
                candidate.mkdir()
                marker.write_text(json.dumps(ownership, indent=2) + "\n")
            return function(*args, **kwargs)

    return run
