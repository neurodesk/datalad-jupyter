"""Unit and handler tests for input validation, bounded clone state, and config lookups."""

import asyncio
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
from tornado.web import Application

import datalad_jupyter.handler as handler_mod
from datalad_jupyter.handler import default_handlers
from dataset import (
    CloneStatus,
    derive_dataset_name,
    validate_clone_url,
)


class _StubIdentityProvider(IdentityProvider):
    def get_user(self, handler):
        return User(username="test")


@pytest_asyncio.fixture
async def http_server(tmp_datasets_dir):
    """Run the Tornado handlers on localhost with a mock DataladAPI."""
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
        identity_provider=_StubIdentityProvider(),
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


class TestCloneUrlValidation:
    @pytest.mark.parametrize(
        "valid_url,expected_name",
        [
            ("https://github.com/org/repo.git", "repo"),
            ("https://github.com/org/repo", "repo"),
            ("https://example.com/org/my-study.git/", "my-study"),
            ("http://example.com/datasets/study01.git", "study01"),
            ("git://git.example.org/org/study02.git", "study02"),
            ("ssh://git@github.com/org/study03.git", "study03"),
            ("git@github.com:org/repo.git", "repo"),
            ("git@github.com:org/repo", "repo"),
            ("git@gin.g-node.org:user/my-dataset.git/", "my-dataset"),
            ("user_1@git.example.org:repo.git", "repo"),
        ],
    )
    def test_accepts_allowed_remote_and_scp_urls(self, valid_url, expected_name):
        assert validate_clone_url(valid_url) == valid_url
        assert derive_dataset_name(valid_url) == expected_name

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "   ",
            "file:///etc/passwd",
            "file://localhost/tmp/repo",
            "ext::sh -c echo",
            "/tmp/local-repo",
            "./relative-repo",
            "../parent-repo",
            "plain-local-name",
            "--upload-pack=helper",
            "-oProxyCommand=helper",
            "git@-badhost:org/repo.git",
            "-git@github.com:org/repo.git",
            "ftp://example.com/repo.git",
            "https://-badhost/org/repo.git",
            "https://example.com/org/repo.git\n--extra",
        ],
    )
    def test_rejects_disallowed_urls(self, bad_url):
        with pytest.raises(ValueError):
            validate_clone_url(bad_url)

    @pytest.mark.asyncio
    async def test_start_clone_supports_scp_url_and_passes_double_dash(
        self, api, tmp_datasets_dir
    ):
        with patch("dataset._find_datalad", return_value="/usr/bin/datalad"):
            with patch("dataset.create_subprocess_exec") as mock_exec:
                proc = AsyncMock()
                proc.communicate = AsyncMock(return_value=(b"", b""))
                proc.returncode = 0
                mock_exec.return_value = proc

                clone_id = api.start_clone("git@github.com:neurodesk/example.git")
                await asyncio.sleep(0.05)

        expected_dest = os.path.join(tmp_datasets_dir, "example")
        assert mock_exec.call_args[0] == (
            "/usr/bin/datalad",
            "clone",
            "--",
            "git@github.com:neurodesk/example.git",
            expected_dest,
        )
        assert api.get_clone_status(clone_id)["status"] == CloneStatus.COMPLETED

    def test_start_clone_rejects_bad_derived_dest(self, api, tmp_datasets_dir):
        outside = Path(tmp_datasets_dir).parent / "outside"
        outside.mkdir()
        os.symlink(outside, Path(tmp_datasets_dir) / "escape_ds")

        with patch("dataset._find_datalad", return_value="/usr/bin/datalad"):
            for bad_url in (
                "https://example.com/",
                "https://example.com/org/..",
                "https://example.com/org/.",
                "https://example.com/org/.git",
                "https://example.com/org/escape_ds.git",
            ):
                with pytest.raises(ValueError):
                    api.start_clone(bad_url)


class TestTreeSubpathValidation:
    @pytest.mark.asyncio
    async def test_list_tree_rejects_leading_slash_and_outside_paths(
        self, api, make_fake_dataset, tmp_datasets_dir
    ):
        ds_path = make_fake_dataset("ds_tree")
        outside = Path(tmp_datasets_dir).parent / "outside_dir"
        outside.mkdir()
        os.symlink(outside, Path(ds_path) / "link_out")

        for bad_subpath in ("/etc", "//etc/passwd", "../other", "sub/../../outside", "link_out"):
            with pytest.raises(ValueError):
                await api.list_tree(ds_path, bad_subpath)

        # Root and '.' remain valid
        root_entries = await api.list_tree(ds_path, "")
        dot_entries = await api.list_tree(ds_path, ".")
        assert root_entries == dot_entries
        assert [e["name"] for e in root_entries] == ["link_out"]

    @pytest.mark.asyncio
    async def test_tree_handler_rejects_leading_slash_parent_and_symlink(
        self, http_server, tmp_datasets_dir
    ):
        base_url, client, mock_api = http_server
        ds = Path(tmp_datasets_dir) / "study1"
        ds.mkdir()
        outside = Path(tmp_datasets_dir).parent / "outside_tree"
        outside.mkdir()
        os.symlink(outside, ds / "sym_out")

        for url_suffix in (
            "/dataset/tree/study1//etc/passwd",
            "/dataset/tree/study1/%2Fetc%2Fpasswd",
            "/dataset/tree/study1/..%2Foutside_tree",
            "/dataset/tree/study1/sym_out",
        ):
            with pytest.raises(HTTPClientError) as exc_info:
                await client.fetch(f"{base_url}{url_suffix}")
            assert exc_info.value.code == 403

        mock_api.list_tree = AsyncMock(return_value=[])
        resp = await client.fetch(f"{base_url}/dataset/tree/study1")
        assert resp.code == 200
        resp_slash = await client.fetch(f"{base_url}/dataset/tree/study1/")
        assert resp_slash.code == 200


class TestHandlerValidationAndErrors:
    @pytest.mark.asyncio
    async def test_search_pagination_validation_and_generic_502(self, http_server):
        base_url, client, mock_api = http_server

        for query in (
            "page=abc",
            "per_page=xyz",
            "page=0",
            "page=-2",
            "per_page=0",
            "per_page=-1",
            "per_page=101",
        ):
            with pytest.raises(HTTPClientError) as exc_info:
                await client.fetch(f"{base_url}/dataset/search?{query}")
            assert exc_info.value.code == 400

        mock_api.search = AsyncMock(return_value={"dataset_urls": []})
        resp = await client.fetch(f"{base_url}/dataset/search?page=1&per_page=100")
        assert resp.code == 200

        secret_detail = "internal-upstream-host:9999 connection refused"
        mock_api.search = AsyncMock(side_effect=RuntimeError(secret_detail))
        with pytest.raises(HTTPClientError) as exc_info:
            await client.fetch(f"{base_url}/dataset/search?q=test")
        assert exc_info.value.code == 502
        body = exc_info.value.response.body.decode()
        assert secret_detail not in body

    @pytest.mark.asyncio
    async def test_metadata_dataset_id_validation_and_generic_502(self, http_server):
        base_url, client, mock_api = http_server

        for bad_id in ("abc", "42abc", "42%3Fextra%3D1", "..%2Fother", "-1"):
            with pytest.raises(HTTPClientError) as exc_info:
                await client.fetch(f"{base_url}/dataset/metadata/{bad_id}")
            assert exc_info.value.code == 400

        secret_detail = "upstream-db-trace-secret"
        mock_api.dataset_detail = AsyncMock(side_effect=RuntimeError(secret_detail))
        with pytest.raises(HTTPClientError) as exc_info:
            await client.fetch(f"{base_url}/dataset/metadata/123")
        assert exc_info.value.code == 502
        assert secret_detail not in exc_info.value.response.body.decode()

    @pytest.mark.asyncio
    async def test_dataset_detail_validates_id_and_url_encodes(self, api, mock_http_response):
        for bad_id in ("abc", "12/34", "12?foo=bar", "12\n", ""):
            with pytest.raises(ValueError):
                await api.dataset_detail(bad_id)

        mock_resp = mock_http_response({"id": 987})
        with patch.object(
            api._http_client, "fetch", new_callable=AsyncMock, return_value=mock_resp
        ) as mock_fetch:
            result = await api.dataset_detail("987")
        assert result == {"id": 987}
        assert mock_fetch.call_args[0][0] == "https://registry.datalad.org/api/v2/dataset-urls/987"

    @pytest.mark.asyncio
    async def test_clone_and_get_handlers_handle_empty_and_non_dict_bodies(
        self, http_server, tmp_datasets_dir
    ):
        base_url, client, mock_api = http_server

        for endpoint in ("/dataset/clone", "/dataset/get"):
            for raw_body in ("", "null", "[]"):
                with pytest.raises(HTTPClientError) as exc_info:
                    await client.fetch(f"{base_url}{endpoint}", method="POST", body=raw_body)
                assert exc_info.value.code == 400

        # Invalid URLs rejected at handler layer with 400
        for bad_url in ("file:///etc/passwd", "ext::sh -c true", "--upload-pack=x"):
            with pytest.raises(HTTPClientError) as exc_info:
                await client.fetch(
                    f"{base_url}/dataset/clone",
                    method="POST",
                    body=json.dumps({"url": bad_url}),
                )
            assert exc_info.value.code == 400

        # Valid SCP-style URL accepted at handler layer
        mock_api.start_clone.return_value = "clone-scp"
        resp = await client.fetch(
            f"{base_url}/dataset/clone",
            method="POST",
            body=json.dumps({"url": "git@github.com:org/repo.git"}),
        )
        assert resp.code == 202
        assert json.loads(resp.body) == {"clone_id": "clone-scp"}


class TestBoundedCloneState:
    @pytest.mark.asyncio
    async def test_semaphore_caps_concurrent_clones_and_tracks_tasks(self, api):
        active = 0
        peak = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_exec(*args, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active >= api.MAX_CONCURRENT_CLONES:
                started.set()

            proc = AsyncMock()

            async def communicate():
                await release.wait()
                nonlocal active
                active -= 1
                return (b"", b"")

            proc.communicate = communicate
            proc.returncode = 0
            return proc

        with patch("dataset._find_datalad", return_value="/usr/bin/datalad"):
            with patch("dataset.create_subprocess_exec", side_effect=fake_exec):
                clone_ids = [
                    api.start_clone(f"https://example.com/org/ds-{i}.git")
                    for i in range(8)
                ]
                assert len(api._clone_tasks) == 8
                await asyncio.wait_for(started.wait(), timeout=2.0)
                await asyncio.sleep(0.05)
                assert peak == 4
                release.set()
                await asyncio.gather(*list(api._clone_tasks))

        assert len(api._clone_tasks) == 0
        for cid in clone_ids:
            assert api.get_clone_status(cid)["status"] == CloneStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_evicts_finished_clones_past_max_records_and_ttl(self, api):
        api.MAX_CLONE_RECORDS = 5
        api.CLONE_RECORD_TTL = 3600

        fake_now = [1000.0]

        with patch("dataset.time.monotonic", side_effect=lambda: fake_now[0]):
            # Create 7 finished records -> oldest 2 evicted, 5 remain
            for i in range(7):
                cid = f"clone-{i}"
                api._clones[cid] = {
                    "status": CloneStatus.RUNNING,
                    "url": f"https://example.com/org/ds-{i}.git",
                    "path": f"/tmp/ds-{i}",
                    "error": None,
                }
                fake_now[0] += 1.0
                api._finish_clone(cid, CloneStatus.COMPLETED)

            assert len(api._clones) == 5
            assert api.get_clone_status("clone-0") is None
            assert api.get_clone_status("clone-1") is None
            assert api.get_clone_status("clone-6")["status"] == CloneStatus.COMPLETED

            # Advance clock past 1 hour TTL -> remaining finished records expire
            fake_now[0] += 3601.0
            assert api.get_clone_status("clone-6") is None
            assert len(api._clones) == 0


class TestConfigParserLookups:
    @pytest.mark.asyncio
    async def test_list_cloned_and_show_read_configs_without_subprocesses(
        self, api, make_fake_dataset, tmp_datasets_dir
    ):
        ds_path = make_fake_dataset(
            "cfg_ds",
            url="https://example.com/my%20org/study%201.git",
            ds_id="11111111-2222-3333-4444-555555555555",
        )
        # Add realistic git config lines: valueless keys, duplicate fetch, mixed indentation
        Path(ds_path, ".git", "config").write_text(
            "[core]\n"
            "\tbare\n"
            "    filemode = true\n"
            '[remote "origin"]\n'
            "\turl = https://example.com/my%20org/study%201.git\n"
            "\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
            "\tfetch = +refs/tags/*:refs/tags/*\n"
        )

        # Also test a gitfile worktree/submodule (.git is a file pointing to gitdir)
        sub_ds = Path(tmp_datasets_dir) / "sub_ds"
        sub_ds.mkdir()
        real_gitdir = Path(tmp_datasets_dir).parent / "actual_gitdir"
        real_gitdir.mkdir()
        (real_gitdir / "config").write_text(
            '[remote "origin"]\n\turl = git@github.com:org/sub_ds.git\n'
        )
        (sub_ds / ".git").write_text(f"gitdir: {real_gitdir}\n")

        with patch(
            "dataset.create_subprocess_exec",
            side_effect=AssertionError("subprocess should not be spawned"),
        ):
            cloned = await api.list_cloned()
            shown = await api.show(ds_path)

        by_name = {entry["name"]: entry for entry in cloned}
        assert by_name["cfg_ds"]["url"] == "https://example.com/my%20org/study%201.git"
        assert by_name["sub_ds"]["url"] == "git@github.com:org/sub_ds.git"
        assert shown["url"] == "https://example.com/my%20org/study%201.git"
        assert shown["ds_id"] == "11111111-2222-3333-4444-555555555555"
