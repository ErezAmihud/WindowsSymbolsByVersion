"""Unit test for the "available" badge count in code/gen_docs_index.py.

Run from the repo root: pytest tests/test_gen_docs_index.py
"""

from unittest.mock import patch

from gen_docs_index import VOLATILITY_PDBS, count_available, volatility_index
from uupdump import AvailableArchTypes, BuildInfo
from winsyms import volatility


def build(
    uuid,
    title="Windows 11, version 24H2 (26100.1)",
    arch: AvailableArchTypes = "amd64",
):
    return BuildInfo(title=title, build="26100.1", arch=arch, created=1, uuid=uuid)


def test_count_available_matches_pipeline_scope():
    builds = [
        build("new-1"),
        build("new-2"),
        build("arm-1", arch="arm64"),  # wrong arch
        build("cum-1", title="Cumulative Update for Windows 11 (26100.2)"),
        build("ins-1", title="Windows 11 Insider Preview 10.0.26200.1 (ge_release)"),
        build("pre-1", title="Windows Server Preview build (26080.1)"),
    ]
    with patch("gen_docs_index.listid", return_value=builds):
        assert count_available() == 2


def test_volatility_index_merges_every_build(tmp_path):
    kernel = "ntkrnlmp.pdb,B6CDAA3A3EF13C3B2799115B0470342B1,1"
    tcpip = "tcpip.pdb,256E595DB835F1FABE3DC077E042F3191,1"
    (tmp_path / "u1.manifest").write_text(f",NAMELESS,1\n{kernel}\nntdll.pdb,G1,1\n{tcpip}\n")
    # purged and regenerated manifests may still have CRLF line endings
    (tmp_path / "u2.manifest").write_bytes(f"{tcpip}\r\nxtcpip.pdb,G2,1\r\n".encode())
    done = [{"uuid": "u1", "arch": "amd64"}, {"uuid": "u2", "arch": "x86"}]

    assert volatility_index(done, str(tmp_path)) == {
        "builds": 2,
        "pdbs": [
            {
                "pdb": "ntkrnlmp.pdb",
                "guid": "B6CDAA3A3EF13C3B2799115B0470342B1",
                "arch": ["amd64"],
            },
            {
                "pdb": "tcpip.pdb",
                "guid": "256E595DB835F1FABE3DC077E042F3191",
                "arch": ["amd64", "x86"],
            },
        ],
    }


def test_site_and_cli_agree_on_the_volatility_pdbs():
    assert set(VOLATILITY_PDBS) == set(volatility.VOLATILITY_PDBS)
