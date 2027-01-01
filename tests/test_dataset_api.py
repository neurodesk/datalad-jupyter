"""Tests for dataset.DataladAPI."""

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest

from dataset import CloneStatus, DataladAPI


class TestSearch:
    @pytest.mark.asyncio
    async def test_search_url_encoding_pagination_and_trailing_slash(self, tmp_datasets_dir, mock_http_response):
        api = DataladAPI(
            registry_url="https://registry.datalad.org///",
            datasets_path=tmp_datasets_dir,
        )
        body = {
            "dataset_urls": [{"id": 1, "url": "https://example.com/ds"}],
            "collection_stats": {"summary": {"ds_count": 1}},
        }
        mock_resp = mock_http_response(body)
        with patch.object(api._http_client, "fetch", new_callable=AsyncMock, return_value=mock_resp) as mock_fetch:
            result = await api.search(query="openneuro fmri", page=3, per_page=10)
            await api.search()

        assert result == body

        first_url = urlparse(mock_fetch.call_args_list[0][0][0])
        assert first_url.scheme == "https"
        assert first_url.netloc == "registry.datalad.org"
        assert first_url.path == "/api/v2/dataset-urls"
        assert parse_qs(first_url.query) == {
            "page": ["3"],
            "per_page": ["10"],
            "search": ["openneuro fmri"],
        }

        second_url = urlparse(mock_fetch.call_args_list[1][0][0])
        assert parse_qs(second_url.query) == {"page": ["1"], "per_page": ["20"]}
        assert "search" not in parse_qs(second_url.query)


class TestDatasetDetail:
    @pytest.mark.asyncio
    async def test_detail_builds_url_and_parses_response(self, api, mock_http_response):
        body = {"id": 42, "url": "https://example.com/ds", "ds_id": "abc123"}
        mock_resp = mock_http_response(body)
        with patch.object(api._http_client, "fetch", new_callable=AsyncMock, return_value=mock_resp) as mock_fetch:
            result = await api.dataset_detail(42)

        assert mock_fetch.call_args[0][0] == "https://registry.datalad.org/api/v2/dataset-urls/42"
        assert result == body


class TestListCloned:
    @pytest.mark.asyncio
    async def test_filters_non_datasets_sorts_and_reads_origin_and_bids(
        self, api, tmp_datasets_dir, make_fake_dataset
    ):
        # Plain directory and plain file should be ignored
        (Path(tmp_datasets_dir) / "not_a_dataset").mkdir()
        (Path(tmp_datasets_dir) / "stray.txt").write_text("ignore")

        # Real datasets in unsorted creation order
        z_path = make_fake_dataset("z_dataset", url="https://example.com/z.git")
        Path(z_path, "dataset_description.json").write_text(json.dumps({"Name": "Z BIDS Study"}))

        a_path = make_fake_dataset("a_dataset", url="https://example.com/a.git")
        Path(a_path, "dataset_description.json").write_text("{not valid json")

        # Directory with only .git (no .datalad) is still recognized as a dataset
        git_only = Path(tmp_datasets_dir) / "m_git_only"
        (git_only / ".git").mkdir(parents=True)

        urls = {
            a_path: b"https://example.com/a.git\n",
            str(git_only): b"https://example.com/m.git\n",
            z_path: b"https://example.com/z.git\n",
        }

        async def fake_exec(*args, **kwargs):
            proc = AsyncMock()
            proc.communicate = AsyncMock(return_value=(urls[kwargs["cwd"]], b""))
            proc.returncode = 0
            return proc

        with patch("dataset.create_subprocess_exec", side_effect=fake_exec):
            result = await api.list_cloned()

        assert [r["name"] for r in result] == ["a_dataset", "m_git_only", "z_dataset"]
        assert result[0]["url"] == "https://example.com/a.git"
        assert "bids_name" not in result[0]
        assert result[1]["url"] == "https://example.com/m.git"
        assert result[2]["url"] == "https://example.com/z.git"
        assert result[2]["bids_name"] == "Z BIDS Study"

    @pytest.mark.asyncio
    async def test_git_config_failure_omits_url(self, api, make_fake_dataset):
        make_fake_dataset("broken_ds")
        with patch("dataset.create_subprocess_exec") as mock_exec:
            proc = AsyncMock()
            proc.communicate = AsyncMock(return_value=(b"", b"error"))
            proc.returncode = 1
            mock_exec.return_value = proc
            result = await api.list_cloned()

        assert len(result) == 1
        assert result[0]["name"] == "broken_ds"
        assert "url" not in result[0]


class TestClone:
    def test_start_clone_no_datalad(self, api):
        with patch("dataset._find_datalad", return_value=None):
            with pytest.raises(RuntimeError, match="DataLad CLI not found"):
                api.start_clone("https://example.com/ds.git")

    @pytest.mark.asyncio
    async def test_clone_derives_dest_name_and_completes(self, api, tmp_datasets_dir):
        with patch("dataset._find_datalad", return_value="/usr/bin/datalad"):
            with patch("dataset.create_subprocess_exec") as mock_exec:
                proc = AsyncMock()
                proc.communicate = AsyncMock(return_value=(b"ok\n", b"[INFO] done\n"))
                proc.returncode = 0
                mock_exec.return_value = proc

                clone_id = api.start_clone("https://example.com/org/my-study.git/")
                await asyncio.sleep(0.05)

        expected_dest = os.path.join(tmp_datasets_dir, "my-study")
        mock_exec.assert_called_once()
        cmd_args = mock_exec.call_args[0]
        assert cmd_args == ("/usr/bin/datalad", "clone", "https://example.com/org/my-study.git/", expected_dest)

        status = api.get_clone_status(clone_id)
        assert status["status"] == CloneStatus.COMPLETED
        assert status["path"] == expected_dest
        assert status["log"] == "[INFO] done"

    @pytest.mark.asyncio
    async def test_clone_failure_combines_stdout_and_stderr(self, api):
        with patch("dataset._find_datalad", return_value="/usr/bin/datalad"):
            with patch("dataset.create_subprocess_exec") as mock_exec:
                proc = AsyncMock()
                proc.communicate = AsyncMock(return_value=(
                    b"install(error): /tmp/ds [No working git-annex installation]\n",
                    b"[INFO] Cloning...\n",
                ))
                proc.returncode = 1
                mock_exec.return_value = proc
                clone_id = api.start_clone("https://example.com/ds.git")
                await asyncio.sleep(0.05)

        status = api.get_clone_status(clone_id)
        assert status["status"] == CloneStatus.FAILED
        assert "No working git-annex installation" in status["error"]
        assert "[INFO] Cloning" in status["error"]

    @pytest.mark.asyncio
    async def test_clone_timeout_kills_process_and_marks_failed(self, api):
        async def hang():
            await asyncio.sleep(10)

        with patch("dataset._find_datalad", return_value="/usr/bin/datalad"):
            with patch.object(api, "CLONE_TIMEOUT", 0.01):
                with patch("dataset.create_subprocess_exec") as mock_exec:
                    proc = MagicMock()
                    proc.communicate = AsyncMock(side_effect=hang)
                    proc.kill = MagicMock()
                    proc.wait = AsyncMock(return_value=-9)
                    mock_exec.return_value = proc

                    clone_id = api.start_clone("https://example.com/slow.git")
                    await asyncio.sleep(0.05)

        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()
        status = api.get_clone_status(clone_id)
        assert status["status"] == CloneStatus.FAILED
        assert "timed out" in status["error"].lower()


class TestShow:
    @pytest.mark.asyncio
    async def test_show_aggregates_git_datalad_bids_and_readme_with_cap(self, api, make_fake_dataset):
        ds_path = make_fake_dataset("bids_ds", url="https://example.com/ds.git", ds_id="abc-123")
        desc = {
            "Name": "My BIDS Dataset",
            "Authors": ["Alice", "Bob"],
            "License": "CC0",
            "BIDSVersion": "1.8.0",
            "DatasetDOI": "10.1234/example",
        }
        Path(ds_path, "dataset_description.json").write_text(json.dumps(desc))
        # README.md should take precedence over README.txt and be capped at 10,000 chars
        Path(ds_path, "README.txt").write_text("fallback readme")
        Path(ds_path, "README.md").write_text("A" * 12000)

        with patch("dataset.create_subprocess_exec") as mock_exec:
            proc = AsyncMock()
            proc.communicate = AsyncMock(side_effect=[
                (b"https://example.com/ds.git\n", b""),
                (b"abc-123\n", b""),
            ])
            proc.returncode = 0
            mock_exec.return_value = proc
            result = await api.show(ds_path)

        assert result["name"] == "bids_ds"
        assert result["url"] == "https://example.com/ds.git"
        assert result["ds_id"] == "abc-123"
        assert result["bids_name"] == "My BIDS Dataset"
        assert result["authors"] == ["Alice", "Bob"]
        assert result["license"] == "CC0"
        assert result["bids_version"] == "1.8.0"
        assert result["doi"] == "10.1234/example"
        assert len(result["readme"]) == 10000
        assert result["readme"] == "A" * 10000

    @pytest.mark.asyncio
    async def test_show_tolerates_malformed_bids_json_and_uses_readme_fallback(self, api, make_fake_dataset):
        ds_path = make_fake_dataset("bad_bids_ds")
        Path(ds_path, "dataset_description.json").write_text("{corrupt")
        Path(ds_path, "README.txt").write_text("plain text readme")

        with patch("dataset.create_subprocess_exec") as mock_exec:
            proc = AsyncMock()
            proc.communicate = AsyncMock(side_effect=[
                (b"https://example.com/ds.git\n", b""),
                (b"", b""),
            ])
            proc.returncode = 0
            mock_exec.return_value = proc
            result = await api.show(ds_path)

        assert result["name"] == "bad_bids_ds"
        assert "bids_name" not in result
        assert result["readme"] == "plain text readme"


class TestListTree:
    @pytest.mark.asyncio
    async def test_list_tree_excludes_dotfiles_sorts_and_detects_annex_symlinks(self, api, make_fake_dataset):
        ds_path = make_fake_dataset("tree_ds")
        Path(ds_path, ".hidden").write_text("secret")
        Path(ds_path, "README.md").write_text("hello")
        sub = Path(ds_path, "sub-01")
        sub.mkdir()
        Path(sub, "data.csv").write_text("a,b,c")

        # Create a populated git-annex object and symlink to it
        annex_obj = Path(ds_path, ".git", "annex", "objects", "ab", "cd", "MD5E-s10--obj")
        annex_obj.parent.mkdir(parents=True)
        annex_obj.write_bytes(b"0123456789")
        os.symlink(
            os.path.relpath(annex_obj, ds_path),
            Path(ds_path, "bold.nii.gz"),
        )

        root_entries = await api.list_tree(ds_path)
        assert [e["name"] for e in root_entries] == ["README.md", "bold.nii.gz", "sub-01"]

        by_name = {e["name"]: e for e in root_entries}
        assert by_name["README.md"] == {
            "name": "README.md",
            "type": "file",
            "annexed": False,
            "has_content": True,
            "size": 5,
        }
        assert by_name["bold.nii.gz"] == {
            "name": "bold.nii.gz",
            "type": "file",
            "annexed": True,
            "has_content": True,
            "size": 10,
        }
        assert by_name["sub-01"] == {"name": "sub-01", "type": "dir"}

        sub_entries = await api.list_tree(ds_path, "sub-01")
        assert sub_entries == [
            {
                "name": "data.csv",
                "type": "file",
                "annexed": False,
                "has_content": True,
                "size": 5,
            }
        ]


class TestGetContent:
    @pytest.mark.asyncio
    async def test_get_content_no_datalad(self, api, make_fake_dataset):
        ds_path = make_fake_dataset("get_ds")
        with patch("dataset._find_datalad", return_value=None):
            with pytest.raises(RuntimeError, match="DataLad CLI not found"):
                await api.get_content(ds_path, "file.txt")

    @pytest.mark.asyncio
    async def test_get_content_passes_resolved_target_and_cwd(self, api, make_fake_dataset):
        ds_path = make_fake_dataset("get_dir_ds")
        Path(ds_path, "sub-01").mkdir()
        with patch("dataset._find_datalad", return_value="/usr/bin/datalad"):
            with patch("dataset.create_subprocess_exec") as mock_exec:
                proc = AsyncMock()
                proc.communicate = AsyncMock(return_value=(b"get(ok)\n", b""))
                proc.returncode = 0
                mock_exec.return_value = proc
                result = await api.get_content(ds_path, "sub-01")

        assert result == {"status": "completed"}
        assert mock_exec.call_args[0] == ("/usr/bin/datalad", "get", os.path.join(ds_path, "sub-01"))
        assert mock_exec.call_args[1]["cwd"] == ds_path

    @pytest.mark.asyncio
    async def test_get_content_failure_and_timeout(self, api, make_fake_dataset):
        ds_path = make_fake_dataset("get_fail_ds")
        with patch("dataset._find_datalad", return_value="/usr/bin/datalad"):
            with patch("dataset.create_subprocess_exec") as mock_exec:
                proc = AsyncMock()
                proc.communicate = AsyncMock(return_value=(b"", b"error: not available\n"))
                proc.returncode = 1
                mock_exec.return_value = proc
                result = await api.get_content(ds_path, "missing.dat")
        assert result == {"status": "failed", "error": "error: not available"}

        async def hang():
            await asyncio.sleep(10)

        with patch("dataset._find_datalad", return_value="/usr/bin/datalad"):
            with patch.object(api, "CLONE_TIMEOUT", 0.01):
                with patch("dataset.create_subprocess_exec") as mock_exec:
                    proc = MagicMock()
                    proc.communicate = AsyncMock(side_effect=hang)
                    proc.kill = MagicMock()
                    proc.wait = AsyncMock(return_value=-9)
                    mock_exec.return_value = proc
                    timeout_result = await api.get_content(ds_path, "slow.dat")

        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()
        assert timeout_result["status"] == "failed"
        assert "timed out" in timeout_result["error"].lower()
