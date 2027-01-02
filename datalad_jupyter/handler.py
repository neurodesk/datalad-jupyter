"""Tornado request handlers for the DataLad Jupyter extension."""

import json
import logging
import os

from tornado import web
from jupyter_server.base.handlers import JupyterHandler

from dataset import (
    DATASET_ID_RE,
    derive_dataset_name,
    safe_dataset_path,
    safe_subpath,
    validate_clone_url,
)

log = logging.getLogger(__name__)

# Global DataladAPI instance, set by __init__._load_jupyter_server_extension
DATALAD = None

MAX_PER_PAGE = 100


def _safe_dataset_path(datasets_path, name):
    """Resolve a dataset path and verify it stays within the datasets directory."""
    try:
        return safe_dataset_path(datasets_path, name)
    except ValueError:
        raise web.HTTPError(403, "Access denied")


def _safe_subpath(dataset_path, subpath, allow_root=False):
    """Resolve a subpath within a dataset and verify it stays inside dataset_path."""
    try:
        return safe_subpath(dataset_path, subpath, allow_root=allow_root)
    except ValueError:
        raise web.HTTPError(403, "Access denied")


class DatasetSearchHandler(JupyterHandler):
    """Proxy search requests to the DataLad registry API."""

    @web.authenticated
    async def get(self):
        query = self.get_query_argument("q", default=None)
        try:
            page = int(self.get_query_argument("page", default="1"))
            per_page = int(self.get_query_argument("per_page", default="20"))
        except ValueError:
            raise web.HTTPError(400, "Invalid pagination parameters")
        if page < 1 or per_page < 1 or per_page > MAX_PER_PAGE:
            raise web.HTTPError(
                400,
                f"Invalid pagination parameters: page must be >= 1 and per_page between 1 and {MAX_PER_PAGE}",
            )
        try:
            result = await DATALAD.search(query=query, page=page, per_page=per_page)
        except Exception as e:
            log.error("Registry search failed: %s", e)
            raise web.HTTPError(502, "Registry search failed")
        self.finish(json.dumps(result))


class DatasetListHandler(JupyterHandler):
    """List locally cloned datasets."""

    @web.authenticated
    async def get(self):
        datasets = await DATALAD.list_cloned()
        self.finish(json.dumps(datasets))


class DatasetCloneHandler(JupyterHandler):
    """Start an async clone operation."""

    @web.authenticated
    async def post(self):
        body = self.get_json_body() or {}
        if not isinstance(body, dict):
            raise web.HTTPError(400, "Invalid request body")
        url = body.get("url")
        if not isinstance(url, str) or not url:
            raise web.HTTPError(400, "url missing from request body")
        try:
            validate_clone_url(url)
            name = derive_dataset_name(url)
        except ValueError as e:
            raise web.HTTPError(400, str(e))
        _safe_dataset_path(DATALAD.datasets_path, name)
        try:
            clone_id = DATALAD.start_clone(url)
        except ValueError as e:
            raise web.HTTPError(400, str(e))
        except RuntimeError as e:
            self.set_status(500)
            self.finish(json.dumps({"error": str(e)}))
            return
        self.set_status(202)
        self.finish(json.dumps({"clone_id": clone_id}))


class DatasetCloneStatusHandler(JupyterHandler):
    """Poll the status of a clone operation."""

    @web.authenticated
    async def get(self, clone_id):
        status = DATALAD.get_clone_status(clone_id)
        if status is None:
            raise web.HTTPError(404, "Clone operation not found")
        self.finish(json.dumps(status))


class DatasetConfigHandler(JupyterHandler):
    """Return extension configuration."""

    @web.authenticated
    async def get(self):
        self.finish(json.dumps({
            "registry_url": DATALAD.registry_url,
            "datasets_path": DATALAD.datasets_path,
            "datalad_available": DATALAD.datalad_available,
        }))


class DatasetShowHandler(JupyterHandler):
    """Show metadata for a locally cloned dataset."""

    @web.authenticated
    async def get(self, name):
        path = _safe_dataset_path(DATALAD.datasets_path, name)
        info = await DATALAD.show(path)
        if info is None:
            raise web.HTTPError(404, "Dataset not found")
        self.finish(json.dumps(info))


class DatasetTreeHandler(JupyterHandler):
    """List directory contents within a cloned dataset."""

    @web.authenticated
    async def get(self, name, subpath=""):
        path = _safe_dataset_path(DATALAD.datasets_path, name)
        _safe_subpath(path, subpath, allow_root=True)
        try:
            entries = await DATALAD.list_tree(path, subpath)
        except ValueError:
            raise web.HTTPError(403, "Access denied")
        if entries is None:
            raise web.HTTPError(404, "Directory not found")
        self.finish(json.dumps(entries))


class DatasetGetHandler(JupyterHandler):
    """Run datalad get on a file/directory within a cloned dataset."""

    @web.authenticated
    async def post(self):
        body = self.get_json_body() or {}
        if not isinstance(body, dict):
            raise web.HTTPError(400, "Invalid request body")
        name = body.get("name")
        subpath = body.get("path")
        if not isinstance(name, str) or not isinstance(subpath, str) or not name or not subpath:
            raise web.HTTPError(400, "name and path required")
        dataset_path = _safe_dataset_path(DATALAD.datasets_path, name)
        # Validate subpath doesn't escape the dataset
        _safe_subpath(dataset_path, subpath, allow_root=False)
        try:
            result = await DATALAD.get_content(dataset_path, subpath)
        except RuntimeError as e:
            raise web.HTTPError(500, str(e))
        self.finish(json.dumps(result))


class DatasetMetadataHandler(JupyterHandler):
    """Fetch detail and metadata for a dataset by registry ID."""

    @web.authenticated
    async def get(self, dataset_id):
        if not DATASET_ID_RE.match(dataset_id):
            raise web.HTTPError(400, "Invalid dataset_id")
        try:
            result = await DATALAD.dataset_detail(dataset_id)
        except ValueError:
            raise web.HTTPError(400, "Invalid dataset_id")
        except Exception as e:
            log.error("Registry metadata fetch failed: %s", e)
            raise web.HTTPError(502, "Registry metadata fetch failed")
        self.finish(json.dumps(result))


default_handlers = [
    (r"/dataset/search", DatasetSearchHandler),
    (r"/dataset/metadata/([^/]+)", DatasetMetadataHandler),
    (r"/dataset/clone/([^/]+)", DatasetCloneStatusHandler),
    (r"/dataset/clone", DatasetCloneHandler),
    (r"/dataset/config", DatasetConfigHandler),
    (r"/dataset/tree/([^/]+)/(.*)", DatasetTreeHandler),
    (r"/dataset/tree/([^/]+)", DatasetTreeHandler),
    (r"/dataset/get", DatasetGetHandler),
    (r"/dataset/show/([^/]+)", DatasetShowHandler),
    (r"/dataset", DatasetListHandler),
]
