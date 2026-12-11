"""Code Studio: file tree + file read/write helpers for a workspace's generated project folder."""
from pathlib import Path

SKIP_DIRS = {'__pycache__', '.pytest_cache', 'venv', '.venv', '.git', 'node_modules'}
SKIP_FILES = {'report.xml'}


class PathError(Exception):
    """The requested path is not a file inside the project folder."""


def safe_path(project_dir, rel):
    """Resolves rel (a path relative to project_dir) and refuses anything that escapes project_dir."""
    rel = (rel or '').strip().lstrip('/\\')
    if not rel:
        raise PathError('No path given.')
    candidate = (project_dir / rel).resolve()
    base = project_dir.resolve()
    if candidate != base and base not in candidate.parents:
        raise PathError('That path is outside the project folder.')
    return candidate


def list_files(project_dir):
    """Sorted list of file paths (relative, forward-slash) under project_dir, skipping noise directories."""
    if not project_dir.exists():
        return []
    out = []
    for p in sorted(project_dir.rglob('*')):
        if p.is_dir():
            continue
        if SKIP_DIRS & set(p.relative_to(project_dir).parts):
            continue
        if p.name in SKIP_FILES:
            continue
        out.append(str(p.relative_to(project_dir)).replace('\\', '/'))
    return out


def read_file(project_dir, rel):
    path = safe_path(project_dir, rel)
    if not path.is_file():
        raise PathError('File not found.')
    return path.read_text(encoding='utf-8', errors='replace')


def write_file(project_dir, rel, content):
    path = safe_path(project_dir, rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')
