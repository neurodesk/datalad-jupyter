"""API for DataLad dataset operations via registry HTTP API and local CLI."""

import asyncio
import configparser
import json
import os
import re
import shutil
import time
import uuid

from asyncio import create_subprocess_exec
from asyncio.subprocess import PIPE
from pathlib import Path

from tornado.httpclient import AsyncHTTPClient, HTTPClientError
from urllib.parse import urlencode, quote, urlparse

DEFAULT_REGISTRY_URL = "https://registry.datalad.org"
REGISTRY_API_PREFIX = "/api/v2/dataset-urls"
DEFAULT_DATASETS_PATH = os.path.join(Path.home(), "datasets")

ALLOWED_CLONE_SCHEMES = frozenset({"https", "http", "git", "ssh"})
_SCP_URL_RE = re.compile(
    r"^[A-Za-z0-9_][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9.-]*:[^\s]+$"
)
DATASET_ID_RE = re.compile(r"^\d+\Z", re.ASCII)

# Detect datalad CLI at import time (fallback; re-checked on each call)
DATALAD_CMD = shutil.which("datalad")


def _find_datalad():
    """Return path to datalad CLI, re-checking PATH if not found at import time."""
    global DATALAD_CMD
    if DATALAD_CMD is None:
        DATALAD_CMD = shutil.which("datalad")
    return DATALAD_CMD


def validate_clone_url(url):
    """Validate that a clone URL uses an allowed remote scheme or SCP-style SSH syntax."""
    if not isinstance(url, str) or not url:
        raise ValueError("Clone URL must be a non-empty string")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("Clone URL must not contain whitespace or control characters")
    if url.startswith("-"):
        raise ValueError("Clone URL must not start with '-'")

    if "://" in url:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ALLOWED_CLONE_SCHEMES:
            raise ValueError(f"Unsupported clone URL scheme: {parsed.scheme}")
        if not parsed.hostname or parsed.hostname.startswith("-"):
            raise ValueError("Clone URL must include a valid host")
        return url

    if _SCP_URL_RE.match(url):
        return url

    raise ValueError("Unsupported clone URL format")


def derive_dataset_name(url):
    """Derive the local directory name for a validated remote clone URL."""
    validate_clone_url(url)
    if "://" in url:
        path_part = urlparse(url).path.rstrip("/")
    else:
        path_part = url.split(":", 1)[1].rstrip("/")
    name = path_part.rsplit("/", 1)[-1]
    if name.endswith(".git"):
        name = name[:-4]
    return name


def safe_dataset_path(datasets_path, name):
    """Resolve a dataset path and verify it stays within datasets_path."""
    if (
        not isinstance(name, str)
        or not name
        or "\x00" in name
        or name.startswith("/")
        or name.startswith("\\")
        or os.path.isabs(name)
    ):
        raise ValueError("Invalid dataset path")
    base = os.path.realpath(datasets_path)
    resolved = os.path.realpath(os.path.join(base, name))
    if not resolved.startswith(base + os.sep):
        raise ValueError("Dataset path escapes datasets directory")
    return resolved


def safe_subpath(dataset_path, subpath, allow_root=False):
    """Resolve a subpath within dataset_path and verify it stays within dataset_path."""
    base = os.path.realpath(dataset_path)
    if not subpath:
        if allow_root:
            return base
        raise ValueError("Invalid subpath")
    if (
        not isinstance(subpath, str)
        or "\x00" in subpath
        or subpath.startswith("/")
        or subpath.startswith("\\")
        or os.path.isabs(subpath)
    ):
        raise ValueError("Invalid subpath")
    resolved = os.path.realpath(os.path.join(base, subpath))
    if allow_root:
        if resolved != base and not resolved.startswith(base + os.sep):
            raise ValueError("Subpath escapes dataset directory")
    else:
        if not resolved.startswith(base + os.sep):
            raise ValueError("Subpath escapes dataset directory")
    return resolved


def _resolve_git_config_path(dataset_path):
    """Return Path to the git config file for a repository or gitfile worktree."""
    git_entry = Path(dataset_path) / ".git"
    if git_entry.is_dir():
        return git_entry / "config"
    if git_entry.is_file():
        try:
            content = git_entry.read_text(encoding="utf-8", errors="replace")
            for line in content.splitlines():
                line = line.strip()
                if line.startswith("gitdir:"):
                    gitdir = line[len("gitdir:"):].strip()
                    gitdir_path = Path(gitdir)
                    if not gitdir_path.is_absolute():
                        gitdir_path = (Path(dataset_path) / gitdir_path).resolve()
                    return gitdir_path / "config"
        except OSError:
            return None
    return None


def _read_git_config_value(config_path, section, option):
    """Read a single option from a git-style INI config file using configparser."""
    if config_path is None or not Path(config_path).is_file():
        return None
    try:
        raw = Path(config_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    normalized = "\n".join(line.lstrip() for line in raw.splitlines())
    parser = configparser.ConfigParser(
        interpolation=None,
        strict=False,
        allow_no_value=True,
    )
    try:
        parser.read_string(normalized)
    except configparser.Error:
        return None

    value = None
    if parser.has_option(section, option):
        value = parser.get(section, option)
    else:
        target_lower = section.lower()
        for sec in parser.sections():
            if sec.lower() == target_lower and parser.has_option(sec, option):
                value = parser.get(sec, option)
                break

    if value is None:
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        value = value[1:-1]
    return value or None


class CloneStatus:
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class DataladAPI:
    """
    API for browsing the DataLad registry and managing local dataset clones.

    Uses HTTP to query the registry and the datalad CLI for clone operations.
    """

    CLONE_TIMEOUT = 10 * 60  # 10 minutes
    MAX_CONCURRENT_CLONES = 4
    MAX_CLONE_RECORDS = 100
    CLONE_RECORD_TTL = 3600  # 1 hour

    def __init__(self, registry_url=None, datasets_path=None):
        self.registry_url = (registry_url or DEFAULT_REGISTRY_URL).rstrip("/")
        self.datasets_path = datasets_path or DEFAULT_DATASETS_PATH
        self._http_client = AsyncHTTPClient()
        # Track in-progress and completed clone operations {clone_id: {status, url, path, error}}
        self._clones = {}
        self._clone_finished_at = {}
        self._clone_tasks = set()
        self._clone_semaphore = None

    @property
    def datalad_available(self):
        return _find_datalad() is not None

    async def search(self, query=None, page=1, per_page=20):
        """
        Search the DataLad registry for datasets.

        :param query: Search query string
        :param page: Page number (1-indexed)
        :param per_page: Results per page
        :return: Registry API response as dict
        """
        params = {"page": page, "per_page": per_page}
        if query:
            params["search"] = query

        url = (
            self.registry_url
            + REGISTRY_API_PREFIX
            + "?"
            + urlencode(params)
        )

        response = await self._http_client.fetch(
            url, request_timeout=10.0, raise_error=True
        )
        return json.loads(response.body)

    async def dataset_detail(self, dataset_id):
        """
        Fetch detail and metadata for a dataset by its registry ID.

        :param dataset_id: Numeric dataset URL ID from the registry
        :return: Registry API response as dict
        """
        dataset_id_str = str(dataset_id)
        if not DATASET_ID_RE.match(dataset_id_str):
            raise ValueError("dataset_id must contain only ASCII digits")

        url = (
            self.registry_url
            + REGISTRY_API_PREFIX
            + "/"
            + quote(dataset_id_str, safe="")
        )

        response = await self._http_client.fetch(
            url, request_timeout=10.0, raise_error=True
        )
        return json.loads(response.body)

    async def list_cloned(self):
        """
        List datasets that have been cloned locally.

        :return: List of dicts with dataset info (name, path, url)
        """
        datasets_dir = Path(self.datasets_path)
        if not datasets_dir.exists():
            return []

        entries = sorted(
            e for e in datasets_dir.iterdir()
            if e.is_dir() and ((e / ".datalad").is_dir() or (e / ".git").exists())
        )
        if not entries:
            return []

        results = []
        for entry in entries:
            info = {"name": entry.name, "path": str(entry)}
            url = _read_git_config_value(
                _resolve_git_config_path(entry), 'remote "origin"', "url"
            )
            if url:
                info["url"] = url
            # Read BIDS name if available
            desc_file = entry / "dataset_description.json"
            if desc_file.is_file():
                try:
                    with open(desc_file) as f:
                        bids = json.load(f)
                    if bids.get("Name"):
                        info["bids_name"] = bids["Name"]
                except (json.JSONDecodeError, OSError):
                    pass
            results.append(info)

        return results

    def _evict_clones(self):
        """Evict finished clone records exceeding TTL or MAX_CLONE_RECORDS."""
        now = time.monotonic()
        expired = [
            cid
            for cid, finished_at in list(self._clone_finished_at.items())
            if now - finished_at >= self.CLONE_RECORD_TTL
        ]
        for cid in expired:
            self._clone_finished_at.pop(cid, None)
            self._clones.pop(cid, None)

        if len(self._clones) > self.MAX_CLONE_RECORDS:
            overflow = len(self._clones) - self.MAX_CLONE_RECORDS
            oldest_finished = sorted(
                self._clone_finished_at.items(), key=lambda item: item[1]
            )
            for cid, _ in oldest_finished[:overflow]:
                self._clone_finished_at.pop(cid, None)
                self._clones.pop(cid, None)

    def _finish_clone(self, clone_id, status, error=None, log=None):
        """Mark a clone record as completed or failed and enforce record limits."""
        record = self._clones.get(clone_id)
        if record is not None:
            record["status"] = status
            if error is not None:
                record["error"] = error
            if log:
                record["log"] = log
            self._clone_finished_at[clone_id] = time.monotonic()
        self._evict_clones()

    def start_clone(self, url):
        """
        Start an async clone operation.

        :param url: Dataset URL to clone
        :return: Clone operation ID
        :raises ValueError: If url or derived destination path is invalid
        :raises RuntimeError: If datalad is not available
        """
        validate_clone_url(url)
        name = derive_dataset_name(url)
        dest = safe_dataset_path(self.datasets_path, name)

        if not self.datalad_available:
            raise RuntimeError(
                "DataLad CLI not found. Install datalad: pip install datalad"
            )

        self._evict_clones()

        clone_id = str(uuid.uuid4())
        self._clones[clone_id] = {
            "status": CloneStatus.PENDING,
            "url": url,
            "path": dest,
            "error": None,
        }

        task = asyncio.ensure_future(self._run_clone(clone_id, url, dest))
        self._clone_tasks.add(task)
        task.add_done_callback(self._clone_tasks.discard)

        return clone_id

    async def _run_clone(self, clone_id, url, dest):
        """Execute the datalad clone subprocess."""
        if self._clone_semaphore is None:
            self._clone_semaphore = asyncio.Semaphore(self.MAX_CONCURRENT_CLONES)

        async with self._clone_semaphore:
            record = self._clones.get(clone_id)
            if record is not None:
                record["status"] = CloneStatus.RUNNING

            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)

                proc = await create_subprocess_exec(
                    _find_datalad(), "clone", "--", url, dest,
                    stdout=PIPE, stderr=PIPE,
                )
                try:
                    stdout, stderr = await asyncio.wait_for(
                        proc.communicate(), timeout=self.CLONE_TIMEOUT
                    )
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    self._finish_clone(
                        clone_id,
                        CloneStatus.FAILED,
                        error="Clone timed out after 10 minutes",
                    )
                    return

                stderr_text = stderr.decode(errors="replace").strip()
                stdout_text = stdout.decode(errors="replace").strip()
                if proc.returncode == 0:
                    self._finish_clone(
                        clone_id,
                        CloneStatus.COMPLETED,
                        log=stderr_text or None,
                    )
                else:
                    # datalad writes install(error) results to stdout
                    combined = "\n".join(filter(None, [stdout_text, stderr_text]))
                    error = (
                        f"datalad clone exited with code {proc.returncode}:\n{combined}"
                        if combined
                        else f"datalad clone exited with code {proc.returncode}"
                    )
                    self._finish_clone(clone_id, CloneStatus.FAILED, error=error)
            except Exception as e:
                self._finish_clone(clone_id, CloneStatus.FAILED, error=str(e))

    def get_clone_status(self, clone_id):
        """
        Get the status of a clone operation.

        :param clone_id: Clone operation ID
        :return: Clone status dict or None
        """
        self._evict_clones()
        return self._clones.get(clone_id)

    async def list_tree(self, dataset_path, subpath=""):
        """
        List directory contents within a cloned dataset.

        :param dataset_path: Root path of the dataset
        :param subpath: Relative subdirectory to list
        :return: List of dicts with entry info (name, type, has_content)
        """
        target = Path(safe_subpath(dataset_path, subpath, allow_root=True))

        if not target.is_dir():
            return None

        entries = []
        for item in sorted(target.iterdir()):
            if item.name.startswith("."):
                continue
            entry = {"name": item.name, "type": "dir" if item.is_dir() else "file"}
            if item.is_file():
                # Check if this is an annex pointer (symlink to .git/annex)
                if item.is_symlink():
                    link_target = str(os.readlink(item))
                    entry["annexed"] = ".git/annex" in link_target
                    entry["has_content"] = item.exists()
                else:
                    entry["annexed"] = False
                    entry["has_content"] = True
                entry["size"] = item.stat().st_size if entry["has_content"] else 0
            entries.append(entry)
        return entries

    async def get_content(self, dataset_path, subpath):
        """
        Run `datalad get` to fetch content for a file or directory.

        :param dataset_path: Root path of the dataset
        :param subpath: Relative path within the dataset to get
        :return: Dict with status and error info
        """
        if not self.datalad_available:
            raise RuntimeError("DataLad CLI not found")

        target = Path(dataset_path) / subpath
        proc = await create_subprocess_exec(
            _find_datalad(), "get", str(target),
            cwd=dataset_path,
            stdout=PIPE, stderr=PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=self.CLONE_TIMEOUT
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return {"status": "failed", "error": "datalad get timed out"}

        if proc.returncode == 0:
            return {"status": "completed"}
        else:
            return {"status": "failed", "error": stderr.decode().strip()}

    async def show(self, path):
        """
        Get metadata for a locally cloned dataset.

        :param path: Path to the dataset
        :return: Dict with dataset metadata
        """
        dataset_path = Path(path)
        if not dataset_path.is_dir():
            return None

        info = {"path": str(dataset_path), "name": dataset_path.name}

        # Get git remote URL from .git/config directly
        origin_url = _read_git_config_value(
            _resolve_git_config_path(dataset_path), 'remote "origin"', "url"
        )
        if origin_url:
            info["url"] = origin_url

        # Get dataset ID from .datalad/config if available
        datalad_config = dataset_path / ".datalad" / "config"
        ds_id = _read_git_config_value(
            datalad_config, 'datalad "dataset"', "id"
        )
        if ds_id:
            info["ds_id"] = ds_id

        # Read BIDS dataset_description.json if present
        desc_file = os.path.join(str(dataset_path), "dataset_description.json")
        if os.path.isfile(desc_file):
            try:
                with open(desc_file) as f:
                    bids_desc = json.load(f)
                if bids_desc.get("Name"):
                    info["bids_name"] = bids_desc["Name"]
                if bids_desc.get("Authors"):
                    info["authors"] = bids_desc["Authors"]
                if bids_desc.get("License"):
                    info["license"] = bids_desc["License"]
                if bids_desc.get("DatasetDOI"):
                    info["doi"] = bids_desc["DatasetDOI"]
                if bids_desc.get("BIDSVersion"):
                    info["bids_version"] = bids_desc["BIDSVersion"]
            except (json.JSONDecodeError, OSError):
                pass

        # Read README if present
        for readme_name in ("README.md", "README", "README.txt", "README.rst"):
            readme_path = os.path.join(str(dataset_path), readme_name)
            if os.path.isfile(readme_path):
                try:
                    with open(readme_path) as f:
                        info["readme"] = f.read(10000)  # cap at 10KB
                except OSError:
                    pass
                break

        return info
