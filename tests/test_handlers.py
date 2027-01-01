"""Tests for datalad_jupyter.handler path confinement and HTTP endpoints."""

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import jinja2
import pytest
import pytest_asyncio
from jupyter_server.auth.identity import IdentityProvider, User
from tornado.httpclient import AsyncHTTPClient, HTTPClientError
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.web import Application, HTTPError

import datalad_jupyter.handler as handler_mod
from datalad_jupyter.handler import _safe_dataset_path, default_handlers


class _TestIdentityProvider(IdentityProvider):
    def get_user(self, handler):
        return User(username="test")


class TestSafeDatasetPath:
    def test_valid_and_nested_paths_resolve_inside_datasets_dir(self, tmp_path):
        datasets = tmp_path / "datasets"
        nested = datasets / "org" / "repo"
        nested.mkdir(parents=True)

        assert _safe_dataset_path(str(datasets), "org") == str((datasets / "org").resolve())
        assert _safe_dataset_path(str(datasets), "org/repo") == str(nested.resolve())

    @pytest.mark.parametrize(
        "bad_name",
        [
            "",
            ".",
            "../etc/passwd",
            "../../tmp",
            "../datasets_sibling/ds",
        ],
    )
    def test_rejects_root_traversal_and_prefix_sibling(self, tmp_path, bad_name):
        datasets = tmp_path / "datasets"
        datasets.mkdir()
        (tmp_path / "datasets_sibling" / "ds").mkdir(parents=True)

        with pytest.raises(HTTPError) as exc_info:
            _safe_dataset_path(str(datasets), bad_name)
        assert exc_info.value.status_code == 403

    def test_rejects_symlink_escaping_datasets_dir(self, tmp_path):
        datasets = tmp_path / "datasets"
        datasets.mkdir()
        outside = tmp_path / "outside_secret"
        outside.mkdir()
        escape_link = datasets / "escape"
        os.symlink(outside, escape_link)

        with pytest.raises(HTTPError) as exc_info:
            _safe_dataset_path(str(datasets), "escape")
        assert exc_info.value.status_code == 403


@pytest_asyncio.fixture
async def handler_server(tmp_datasets_dir):
    """Run the real Tornado handlers on an ephemeral localhost port with auth stubbed."""
    mock_api = MagicMock()
    mock_api.registry_url = "https://registry.datalad.org"
    mock_api.datasets_path = tmp_datasets_dir
    mock_api.datalad_available = True

    jinja_env = jinja2.Environment(
        loader=jinja2.DictLoader({"error.html": "{{ status_code }} {{ message }}"})
    )
    app = Application(
        default_handlers,
        base_url="/",
        cookie_secret="test-secret",
        disable_check_xsrf=True,
        login_url="/login",
        identity_provider=_TestIdentityProvider(),
        jinja2_env=jinja_env,
    )
    sockets = bind_sockets(0, address="127.0.0.1")
    port = sockets[0].getsockname()[1]
    server = HTTPServer(app)
    server.add_sockets(sockets)

    client = AsyncHTTPClient()
    base_url = f"http://127.0.0.1:{port}"

    with patch.object(handler_mod, "DATALAD", mock_api):
        yield base_url, client, mock_api

    server.stop()
    await server.close_all_connections()


class TestHTTPHandlers:
    @pytest.mark.asyncio
    async def test_search_forwards_params_and_maps_errors_to_502(self, handler_server):
        base_url, client, mock_api = handler_server
        mock_api.search = AsyncMock(return_value={"dataset_urls": [{"id": 1}]})

        resp = await client.fetch(f"{base_url}/dataset/search?q=fmri+bold&page=2&per_page=15")
        assert resp.code == 200
        assert json.loads(resp.body) == {"dataset_urls": [{"id": 1}]}
        mock_api.search.assert_awaited_once_with(query="fmri bold", page=2, per_page=15)

        mock_api.search = AsyncMock(side_effect=RuntimeError("upstream down"))
        with pytest.raises(HTTPClientError) as exc_info:
            await client.fetch(f"{base_url}/dataset/search?q=test")
        assert exc_info.value.code == 502

    @pytest.mark.asyncio
    async def test_clone_and_status_lifecycle(self, handler_server):
        base_url, client, mock_api = handler_server

        # Missing url -> 400
        with pytest.raises(HTTPClientError) as exc_info:
            await client.fetch(f"{base_url}/dataset/clone", method="POST", body=json.dumps({}))
        assert exc_info.value.code == 400

        # Missing datalad CLI -> 500 JSON error
        mock_api.start_clone.side_effect = RuntimeError("DataLad CLI not found")
        with pytest.raises(HTTPClientError) as exc_info:
            await client.fetch(
                f"{base_url}/dataset/clone",
                method="POST",
                body=json.dumps({"url": "https://example.com/ds.git"}),
            )
        assert exc_info.value.code == 500
        assert "DataLad CLI not found" in json.loads(exc_info.value.response.body)["error"]

        # Valid clone -> 202 + status poll -> 200, unknown id -> 404
        mock_api.start_clone.side_effect = None
        mock_api.start_clone.return_value = "clone-123"
        resp = await client.fetch(
            f"{base_url}/dataset/clone",
            method="POST",
            body=json.dumps({"url": "https://example.com/ds.git"}),
        )
        assert resp.code == 202
        assert json.loads(resp.body) == {"clone_id": "clone-123"}

        mock_api.get_clone_status.return_value = {"status": "running", "url": "https://example.com/ds.git"}
        status_resp = await client.fetch(f"{base_url}/dataset/clone/clone-123")
        assert status_resp.code == 200
        assert json.loads(status_resp.body)["status"] == "running"

        mock_api.get_clone_status.return_value = None
        with pytest.raises(HTTPClientError) as exc_info:
            await client.fetch(f"{base_url}/dataset/clone/unknown-id")
        assert exc_info.value.code == 404

    @pytest.mark.asyncio
    async def test_show_and_tree_confinement_and_404(self, handler_server, tmp_datasets_dir):
        base_url, client, mock_api = handler_server
        ds_dir = Path(tmp_datasets_dir) / "study1"
        ds_dir.mkdir()

        # Show: valid -> 200, missing -> 404, traversal -> 403
        mock_api.show = AsyncMock(return_value={"name": "study1"})
        resp = await client.fetch(f"{base_url}/dataset/show/study1")
        assert resp.code == 200
        assert json.loads(resp.body) == {"name": "study1"}
        mock_api.show.assert_awaited_once_with(str(ds_dir.resolve()))

        mock_api.show = AsyncMock(return_value=None)
        with pytest.raises(HTTPClientError) as exc_info:
            await client.fetch(f"{base_url}/dataset/show/missing")
        assert exc_info.value.code == 404

        with pytest.raises(HTTPClientError) as exc_info:
            await client.fetch(f"{base_url}/dataset/show/..%2Fetc%2Fpasswd")
        assert exc_info.value.code == 403

        # Tree: valid subpath -> 200, missing dir -> 404
        mock_api.list_tree = AsyncMock(return_value=[{"name": "sub-01", "type": "dir"}])
        tree_resp = await client.fetch(f"{base_url}/dataset/tree/study1/anat")
        assert tree_resp.code == 200
        mock_api.list_tree.assert_awaited_once_with(str(ds_dir.resolve()), "anat")

        mock_api.list_tree = AsyncMock(return_value=None)
        with pytest.raises(HTTPClientError) as exc_info:
            await client.fetch(f"{base_url}/dataset/tree/study1/no_such_dir")
        assert exc_info.value.code == 404

    @pytest.mark.asyncio
    async def test_get_handler_validates_body_and_blocks_subpath_traversal(self, handler_server, tmp_datasets_dir):
        base_url, client, mock_api = handler_server
        ds1 = Path(tmp_datasets_dir) / "ds1"
        ds2 = Path(tmp_datasets_dir) / "ds2"
        ds1.mkdir()
        ds2.mkdir()
        (ds2 / "secret.nii").write_text("secret")
        os.symlink(ds2 / "secret.nii", ds1 / "escape_link.nii")

        # Missing required fields -> 400
        with pytest.raises(HTTPClientError) as exc_info:
            await client.fetch(f"{base_url}/dataset/get", method="POST", body=json.dumps({"name": "ds1"}))
        assert exc_info.value.code == 400

        # Subpath traversal via .. or symlink outside dataset -> 403
        for bad_path in ("../ds2/secret.nii", "escape_link.nii", "."):
            with pytest.raises(HTTPClientError) as exc_info:
                await client.fetch(
                    f"{base_url}/dataset/get",
                    method="POST",
                    body=json.dumps({"name": "ds1", "path": bad_path}),
                )
            assert exc_info.value.code == 403

        # Valid request -> delegates to get_content
        mock_api.get_content = AsyncMock(return_value={"status": "completed"})
        resp = await client.fetch(
            f"{base_url}/dataset/get",
            method="POST",
            body=json.dumps({"name": "ds1", "path": "sub-01/bold.nii.gz"}),
        )
        assert resp.code == 200
        assert json.loads(resp.body) == {"status": "completed"}
        mock_api.get_content.assert_awaited_once_with(str(ds1.resolve()), "sub-01/bold.nii.gz")

    @pytest.mark.asyncio
    async def test_metadata_config_and_list_handlers(self, handler_server, tmp_datasets_dir):
        base_url, client, mock_api = handler_server

        # Config
        cfg_resp = await client.fetch(f"{base_url}/dataset/config")
        assert cfg_resp.code == 200
        assert json.loads(cfg_resp.body) == {
            "registry_url": "https://registry.datalad.org",
            "datasets_path": tmp_datasets_dir,
            "datalad_available": True,
        }

        # List cloned
        mock_api.list_cloned = AsyncMock(return_value=[{"name": "ds1"}])
        list_resp = await client.fetch(f"{base_url}/dataset")
        assert list_resp.code == 200
        assert json.loads(list_resp.body) == [{"name": "ds1"}]

        # Metadata: 200 on success, 502 on registry error
        mock_api.dataset_detail = AsyncMock(return_value={"id": 42})
        meta_resp = await client.fetch(f"{base_url}/dataset/metadata/42")
        assert meta_resp.code == 200
        assert json.loads(meta_resp.body) == {"id": 42}

        mock_api.dataset_detail = AsyncMock(side_effect=RuntimeError("timeout"))
        with pytest.raises(HTTPClientError) as exc_info:
            await client.fetch(f"{base_url}/dataset/metadata/42")
        assert exc_info.value.code == 502
