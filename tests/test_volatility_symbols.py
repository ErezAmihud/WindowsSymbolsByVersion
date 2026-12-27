"""Tests for the published volatility-symbols/ directory: written by
code/volatility_symbols.py, read by cli/src/winsyms/prebuilt.py. No network.

Run from the repo root: pytest tests/test_volatility_symbols.py
"""

import json
import os
import re

import pytest
import volatility_symbols as vs
from winsyms import prebuilt
from winsyms.volatility import PdbRef, Report, UnsupportedPdb

EMPTY = {"files": {}, "unavailable": {}}
KERNEL = PdbRef("ntkrnlmp.pdb", "A" * 32 + "1")
KERNEL_X86 = PdbRef("ntkrpamp.pdb", "B" * 32 + "1")
TCPIP = PdbRef("tcpip.pdb", "C" * 32 + "1")
MISSING = PdbRef("tcpip.pdb", "D" * 32 + "1")
UNSUPPORTED = PdbRef("cryptdll.pdb", "E" * 32 + "1")
REFS = [KERNEL, KERNEL_X86, TCPIP, MISSING, UNSUPPORTED]
PUBLISHED = REFS[:3]
BUILDS = [
    {
        "title": "Windows 11, version 24H2 (26100.1297)",
        "build": "26100.1297",
        "arch": "amd64",
        "refs": [KERNEL, TCPIP, UNSUPPORTED],
    },
    {
        "title": "Feature update to Windows 10, version 21H1 (19043.1826)",
        "build": "19043.1826",
        "arch": "x86",
        "refs": [KERNEL_X86, MISSING],
    },
]


def fake_download(manifest_text, store):
    for line in manifest_text.splitlines():
        ref = PdbRef(*line.split(",")[:2])
        if ref != MISSING:
            path = ref.store_path(store)
            os.makedirs(os.path.dirname(path))
            with open(path, "w") as f:
                f.write(ref.name)


def fake_convert(pdb_path, out_path, pdb_name):
    if pdb_name == UNSUPPORTED.name:
        raise UnsupportedPdb("nope")
    with open(out_path, "wb") as f:
        f.write(pdb_name.encode())


@pytest.fixture
def site(tmp_path):
    """volatility-symbols/ after publishing two shards, as in the workflow."""
    new = tmp_path / "new"
    new.mkdir()
    for n, shard in enumerate([REFS[:2], REFS[2:]]):
        part = vs.convert_shard(shard, str(new), fake_download, fake_convert, lambda ref: True)
        (new / f"part-{n}.json").write_text(json.dumps(part))
    root = tmp_path / "volatility-symbols"
    root.mkdir()
    vs.publish(str(root), str(new), BUILDS)
    return root


def links(page):
    """Local link targets of a markdown page, resolved to paths."""
    targets = re.findall(r"\]\(([^)#]+)", page.read_text())
    return [page.parent / t.split("?")[0] for t in targets if not t.startswith("https:")]


def test_every_link_on_the_version_pages_is_a_real_file(site):
    linked = [p.resolve() for page in (site / "builds").glob("*.md") for p in links(page)]
    assert all(p.exists() for p in linked)
    assert {p for p in linked if p.suffix == ".xz"} == {(site / r.isf_key) for r in PUBLISHED}


def test_readme_leads_to_every_version(site):
    readme = (site / "README.md").read_text()
    assert "[Windows 11, version 24H2 (26100)](builds/26100.md) | 1 |" in readme
    assert "[Windows 10, version 21H1 (19043)](builds/19043.md) | 1 |" in readme
    assert all(p.exists() for p in links(site / "README.md") if "cli" not in p.parts)


def test_version_name_ignores_vague_titles():
    titles = [
        "Windows Server 2025 (26100.1)",
        "Security Update for Windows 11 (26100.3)",
        "Windows 11, version 24H2 (26100.2) amd64",
    ]
    assert vs._version_name(titles) == "Windows 11, version 24H2 / Windows Server 2025"
    assert vs._version_name(["Update for Windows 11 (1.2)"]) == "Update for Windows 11"


def test_pages_say_when_a_pdb_is_not_public(site):
    assert "not public" in (site / "builds" / "19043.md").read_text()


def test_publishing_again_keeps_earlier_tables(site, tmp_path):
    late = tmp_path / "late"
    (late / "windows" / "tcpip.pdb").mkdir(parents=True)
    (late / MISSING.isf_key).write_bytes(b"late")
    part = {"files": {MISSING.isf_key: "hash"}, "unavailable": {}}
    (late / "part-0.json").write_text(json.dumps(part))

    vs.publish(str(site), str(late), BUILDS)

    index = vs.load_index(site / "index.json")
    assert set(index["files"]) == {r.isf_key for r in [*PUBLISHED, MISSING]}
    assert index["unavailable"] == {UNSUPPORTED.isf_key: "unsupported"}


def test_cli_downloads_what_was_published(site, tmp_path):
    index = vs.load_index(site / "index.json")
    unknown = PdbRef("new.pdb", "F" * 32 + "1")
    out, report, requests = tmp_path / "out", Report(), []

    def fetch_file(path):
        requests.append(path)
        return (site / path).read_bytes()

    remaining = prebuilt.download(index, [*REFS, unknown], str(out), report, fetch_file)

    assert remaining == [unknown]
    assert report.missing == [MISSING] and [r for r, _ in report.unsupported] == [UNSUPPORTED]
    assert all((out / r.isf_relpath()).read_bytes() == r.name.encode() for r in PUBLISHED)

    requests.clear()
    report = Report()
    prebuilt.download(index, REFS, str(out), report, fetch_file)
    assert requests == [] and len(report.existing) == 3


def test_cli_rejects_a_corrupted_download(site, tmp_path):
    index = vs.load_index(site / "index.json")
    with pytest.raises(SystemExit, match="corrupted"):
        prebuilt.download(index, REFS, str(tmp_path / "out"), Report(), lambda path: b"x")
    assert not list((tmp_path / "out").rglob("*.xz"))


def test_unconfirmed_missing_pdbs_are_left_for_the_next_run(tmp_path):
    part = vs.convert_shard(
        [MISSING], str(tmp_path), fake_download, fake_convert, absent=lambda ref: False
    )
    assert part == EMPTY


def test_plan_skips_published_and_balances_shards(monkeypatch):
    monkeypatch.setattr(vs, "SHARD_SIZE", 2)
    index = {"files": {KERNEL.isf_key: ""}, "unavailable": {MISSING.isf_key: "missing"}}
    shards = vs.plan(REFS, index)
    assert [len(s) for s in shards] == [2, 2]
    assert {r for s in shards for r in s} == set(REFS[1:])  # MISSING is retried with new work


def test_plan_is_empty_when_only_missing_pdbs_are_left():
    assert vs.plan([MISSING], {"files": {}, "unavailable": {MISSING.isf_key: "missing"}}) == []


def test_plan_limit():
    assert vs.plan(REFS, EMPTY, limit=2) == [REFS[:2]]
