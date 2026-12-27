"""Tests for `winsyms volatility` (cli/src/winsyms/volatility.py).

The download (pdblister) and conversion (volatility3) steps are injected, so
these run with no network, no pdblister and no volatility3 installed.

Run from the repo root: pytest tests/test_cli_volatility.py
"""

import os
import sys

import pytest
from winsyms import cli
from winsyms import volatility as wvol

KERNEL = "ntkrnlmp.pdb,B6CDAA3A3EF13C3B2799115B0470342B1,1\n"
MANIFEST = (
    ",0806F2FCC9034CE2A4D2D33ED1D422171,1\n"  # nameless entries exist in real manifests
    + KERNEL
    + "ntdll.pdb,E3C16524B6DB48109A895BFE84669AC11,1\n"
    + "TCPIP.pdb,256E595DB835F1FABE3DC077E042F3191,1\n"
    + "cryptdll.pdb,0123456789ABCDEF0123456789ABCDEF1A,1\n"
)


def refs_by_name(refs):
    return {r.name.lower(): r for r in refs}


def test_select_keeps_only_volatility_pdbs():
    refs = wvol.select(MANIFEST)
    assert sorted(r.name.lower() for r in refs) == ["cryptdll.pdb", "ntkrnlmp.pdb", "tcpip.pdb"]


def test_select_with_explicit_names_is_case_insensitive():
    refs = wvol.select(MANIFEST, names=["NTDLL.PDB"])
    assert [r.name for r in refs] == ["ntdll.pdb"]


def test_select_dedups_repeated_lines():
    assert len(wvol.select(KERNEL + KERNEL)) == 1


def test_isf_path_matches_volatility_layout():
    # Volatility looks up windows/<pdb>/<GUID>-<age>.json.xz with a *decimal* age,
    # while the manifest (symbol-server style) appends the age in hex.
    refs = refs_by_name(wvol.select(MANIFEST))
    assert refs["ntkrnlmp.pdb"].isf_relpath() == os.path.join(
        "windows", "ntkrnlmp.pdb", "B6CDAA3A3EF13C3B2799115B0470342B-1.json.xz"
    )
    assert refs["cryptdll.pdb"].isf_relpath() == os.path.join(
        "windows", "cryptdll.pdb", "0123456789ABCDEF0123456789ABCDEF-26.json.xz"
    )


class FakeDownload:
    """Writes a dummy PDB into the symbol store for every manifest line,
    except names listed in `unpublished` (Microsoft doesn't publish every PDB)."""

    def __init__(self, unpublished=()):
        self.unpublished = set(unpublished)
        self.manifests = []

    def __call__(self, manifest_text, store_dir):
        self.manifests.append(manifest_text)
        for line in manifest_text.splitlines():
            name, key, _ = line.split(",")
            if name in self.unpublished:
                continue
            path = os.path.join(store_dir, name, key, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(f"pdb {name}")


class FakeConvert:
    def __init__(self, fail=()):
        self.fail = set(fail)
        self.calls = []

    def __call__(self, pdb_path, out_path, pdb_name):
        self.calls.append(pdb_name)
        if pdb_name in self.fail:
            raise ValueError("corrupt pdb")
        with open(pdb_path) as f:
            src = f.read()
        with open(out_path, "w") as f:
            f.write(f"isf of {src}")


def test_build_pack_converts_every_published_pdb(tmp_path):
    refs = wvol.select(MANIFEST)
    download, convert = FakeDownload(unpublished={"cryptdll.pdb"}), FakeConvert()

    report = wvol.build_pack(refs, str(tmp_path), download, convert)

    by_name = refs_by_name(refs)
    kernel_isf = tmp_path / by_name["ntkrnlmp.pdb"].isf_relpath()
    assert kernel_isf.read_text() == "isf of pdb ntkrnlmp.pdb"
    assert (tmp_path / by_name["tcpip.pdb"].isf_relpath()).exists()
    assert not (tmp_path / by_name["cryptdll.pdb"].isf_relpath()).exists()
    assert sorted(r.name for r in report.converted) == ["TCPIP.pdb", "ntkrnlmp.pdb"]
    assert [r.name for r in report.missing] == ["cryptdll.pdb"]
    assert report.failed == []


def test_build_pack_skips_isf_files_that_already_exist(tmp_path):
    refs = wvol.select(MANIFEST)
    wvol.build_pack(refs, str(tmp_path), FakeDownload(), FakeConvert())

    download, convert = FakeDownload(), FakeConvert()
    report = wvol.build_pack(refs, str(tmp_path), download, convert)

    assert download.manifests == [] and convert.calls == []
    assert len(report.existing) == 3 and report.converted == []


def test_build_pack_downloads_only_what_is_missing(tmp_path):
    refs = refs_by_name(wvol.select(MANIFEST))
    wvol.build_pack([refs["ntkrnlmp.pdb"]], str(tmp_path), FakeDownload(), FakeConvert())

    download = FakeDownload()
    wvol.build_pack(list(refs.values()), str(tmp_path), download, FakeConvert())

    assert len(download.manifests) == 1
    assert "ntkrnlmp.pdb" not in download.manifests[0]


def test_build_pack_keeps_going_when_one_conversion_fails(tmp_path):
    refs = wvol.select(MANIFEST)
    report = wvol.build_pack(refs, str(tmp_path), FakeDownload(), FakeConvert(fail={"TCPIP.pdb"}))

    assert [r.name for r, _ in report.failed] == ["TCPIP.pdb"]
    assert "corrupt pdb" in str(report.failed[0][1])
    assert len(report.converted) == 2
    # no half-written ISF left behind for the failed one
    assert not (tmp_path / refs_by_name(refs)["tcpip.pdb"].isf_relpath()).exists()


def picklable_convert(pdb_path, out_path, pdb_name):
    """FakeConvert can't report calls back from a worker process; this needs no state."""
    if pdb_name == "TCPIP.pdb":
        raise ValueError("corrupt pdb")
    with open(out_path, "w") as f:
        f.write(f"isf of {pdb_name}")


def test_build_pack_converts_in_parallel_processes(tmp_path):
    refs = wvol.select(MANIFEST)
    report = wvol.build_pack(refs, str(tmp_path), FakeDownload(), picklable_convert, jobs=2)

    assert sorted(r.name for r in report.converted) == ["cryptdll.pdb", "ntkrnlmp.pdb"]
    assert [r.name for r, _ in report.failed] == ["TCPIP.pdb"]
    for ref in report.converted:
        assert (tmp_path / ref.isf_relpath()).read_text() == f"isf of {ref.name}"


def test_build_pack_works_in_batches_so_an_interrupted_run_keeps_its_progress(tmp_path):
    refs = wvol.select(MANIFEST)
    stores = []

    class DiesOnSecondBatch(FakeDownload):
        def __call__(self, manifest_text, store_dir):
            stores.append(store_dir)
            if len(self.manifests) == 1:
                raise KeyboardInterrupt
            super().__call__(manifest_text, store_dir)

    with pytest.raises(KeyboardInterrupt):
        wvol.build_pack(refs, str(tmp_path), DiesOnSecondBatch(), FakeConvert(), batch_size=1)

    # every batch's PDBs are deleted: all builds together are ~16 GB of them
    assert len(stores) == 2 and not any(os.path.exists(s) for s in stores)
    report = wvol.build_pack(refs, str(tmp_path), FakeDownload(), FakeConvert(), batch_size=1)
    assert len(report.existing) == 1 and len(report.converted) == 2


def test_pdbs_volatility_cannot_parse_are_not_failures(tmp_path):
    def convert(pdb_path, out_path, pdb_name):
        raise wvol.UnsupportedPdb("Unhandled leaf_type: 5392")

    report = wvol.build_pack(wvol.select(KERNEL), str(tmp_path), FakeDownload(), convert)

    assert [r.name for r, _ in report.unsupported] == ["ntkrnlmp.pdb"]
    assert report.failed == []


# --- all builds (no query) ---

ALL_BUILDS = {
    "builds": 2,
    "pdbs": [
        {"pdb": "ntkrnlmp.pdb", "guid": "A" * 32 + "1", "arch": ["amd64"]},
        {"pdb": "ntkrpamp.pdb", "guid": "B" * 32 + "1", "arch": ["x86"]},
        {"pdb": "TCPIP.pdb", "guid": "C" * 32 + "1", "arch": ["amd64", "x86"]},
    ],
}


def test_select_all_covers_every_build():
    refs = wvol.select_all(ALL_BUILDS)
    assert [r.name for r in refs] == ["ntkrnlmp.pdb", "ntkrpamp.pdb", "TCPIP.pdb"]


def test_select_all_filters_by_arch():
    refs = wvol.select_all(ALL_BUILDS, arch="x86")
    assert [r.name for r in refs] == ["ntkrpamp.pdb", "TCPIP.pdb"]


def test_scan_builds_finds_a_pdb_across_every_manifest():
    manifests = {
        "b1": "ntdll.pdb," + "1" * 33 + ",1\n" + KERNEL,
        "b2": "ntdll.pdb," + "2" * 33 + ",1\n",
        "b3": "ntdll.pdb," + "2" * 33 + ",1\n",  # same PDB as b2
    }
    refs = wvol.scan_builds(list(manifests), ["ntdll.pdb"], fetch=manifests.__getitem__)
    assert [(r.name, r.key) for r in refs] == [
        ("ntdll.pdb", "1" * 33),
        ("ntdll.pdb", "2" * 33),
    ]


@pytest.fixture
def wired_cli(monkeypatch):
    """The real CLI with the network, pdblister and volatility3 replaced."""
    monkeypatch.setattr(wvol, "require_volatility", lambda: None)
    monkeypatch.setattr(wvol, "load_all", lambda: ALL_BUILDS)
    # nothing published: everything goes through the local conversion
    monkeypatch.setattr(cli.prebuilt, "load", lambda: {"files": {}, "unavailable": {}})
    monkeypatch.setattr(wvol, "convert_with_volatility", FakeConvert())
    monkeypatch.setattr(cli.pdblister, "find_pdblister", lambda explicit: "pdblister")
    download = FakeDownload()
    monkeypatch.setattr(
        cli.pdblister, "run_download", lambda binary, text, store, server: download(text, store)
    )


def isf_files(root):
    return sorted(p.parent.name for p in root.rglob("*.json.xz"))


def test_cli_without_a_query_builds_every_build(wired_cli, tmp_path):
    cli.main(["volatility", "--jobs", "1", "--out", str(tmp_path)])
    assert isf_files(tmp_path) == ["TCPIP.pdb", "ntkrnlmp.pdb", "ntkrpamp.pdb"]


@pytest.fixture
def two_builds(wired_cli, monkeypatch):
    """An index of two builds that both contain the kernel, and one ntdll each."""
    base = {"title": "Windows 11", "arch": "amd64"}
    entries = [
        {**base, "uuid": "u1", "build": "26100.1", "manifest": "1"},
        {**base, "uuid": "u2", "build": "26100.2", "manifest": "2"},
        {**base, "uuid": "u3", "build": "26100.3", "manifest": "3", "arch": "x86"},
    ]
    monkeypatch.setattr(cli.index, "load_index", lambda index_file=None: entries)
    monkeypatch.setattr(
        cli.manifest,
        "build_manifest",
        lambda entry, prefix: f"{KERNEL}ntdll.pdb,{entry['manifest'] * 33},1\n",
    )


def test_cli_with_a_query_builds_only_that_build(two_builds, tmp_path):
    cli.main(["volatility", "26100.1", "--jobs", "1", "--out", str(tmp_path)])
    assert isf_files(tmp_path) == ["ntkrnlmp.pdb"]


def test_cli_pdb_option_adds_to_the_defaults_of_one_build(two_builds, tmp_path):
    cli.main(["volatility", "26100.1", "--pdb", "ntdll", "--jobs", "1", "--out", str(tmp_path)])
    assert isf_files(tmp_path) == ["ntdll.pdb", "ntkrnlmp.pdb"]


def test_cli_pdb_option_adds_to_the_defaults_of_all_builds(two_builds, tmp_path):
    args = ["volatility", "--pdb", "NTDLL.pdb", "--arch", "amd64", "--jobs", "1"]
    cli.main([*args, "--out", str(tmp_path)])
    assert isf_files(tmp_path) == ["TCPIP.pdb", "ntdll.pdb", "ntdll.pdb", "ntkrnlmp.pdb"]


@pytest.mark.parametrize("query", [[], ["26100.1"]])
def test_cli_reports_an_extra_pdb_that_exists_nowhere(two_builds, tmp_path, query):
    with pytest.raises(SystemExit, match="typo.pdb"):
        cli.main(["volatility", *query, "--pdb", "typo", "--out", str(tmp_path)])


def test_cli_needs_no_conversion_tools_when_everything_is_published(
    wired_cli, tmp_path, monkeypatch
):
    def unavailable(*args):
        raise SystemExit("not installed")

    def publish(index, refs, out_dir, report):
        report.downloaded.extend(refs)
        return []

    monkeypatch.setattr(wvol, "require_volatility", unavailable)
    monkeypatch.setattr(cli.pdblister, "find_pdblister", unavailable)
    monkeypatch.setattr(cli.prebuilt, "download", publish)
    cli.main(["volatility", "--out", str(tmp_path)])


def test_cli_rejects_a_local_index_without_a_query(wired_cli, tmp_path):
    with pytest.raises(SystemExit, match="--index"):
        cli.main(["volatility", "--index", "x.json", "--out", str(tmp_path)])


def test_missing_volatility3_explains_how_to_install_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "volatility3", None)  # makes the import fail
    with pytest.raises(SystemExit, match=r"winsyms\[volatility\]"):
        wvol.require_volatility()
