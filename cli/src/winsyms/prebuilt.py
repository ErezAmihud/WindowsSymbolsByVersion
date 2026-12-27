"""Download ready-made Volatility symbol tables instead of converting PDBs.

.github/workflows/volatility.yml converts each PDB once and commits the result
under volatility-symbols/ in the repo, next to an index.json written by
code/volatility_symbols.py:

    {"files": {"windows/<pdb>/<GUID>-<age>.json.xz": "<sha256>"},
     "unavailable": {"windows/...": "missing" | "unsupported"}}
"""

import hashlib
import os
import sys
from concurrent.futures import ThreadPoolExecutor

from winsyms.net import fetch

BASE_URL = (
    "https://raw.githubusercontent.com/ErezAmihud/WindowsSymbolsByVersion/main/volatility-symbols"
)


def load():
    return fetch(f"{BASE_URL}/index.json").json()


def fetch_file(path):
    return fetch(f"{BASE_URL}/{path}").content


def download(index, refs, out_dir, report, fetch_file=fetch_file):
    """Save every published ref under out_dir, recording outcomes in report.

    Returns the refs that aren't published yet and need a local conversion.
    """
    wanted, remaining = [], []
    for ref in refs:
        if os.path.exists(os.path.join(out_dir, ref.isf_relpath())):
            report.existing.append(ref)
        elif ref.isf_key in index["files"]:
            wanted.append(ref)
        elif index["unavailable"].get(ref.isf_key) == "missing":
            report.missing.append(ref)
        elif ref.isf_key in index["unavailable"]:
            report.unsupported.append((ref, "known to be unsupported"))
        else:
            remaining.append(ref)

    def get(ref):
        data = fetch_file(ref.isf_key)
        if hashlib.sha256(data).hexdigest() != index["files"][ref.isf_key]:
            raise SystemExit(f"error: {ref.isf_key} arrived corrupted; rerun to retry")
        target = os.path.join(out_dir, ref.isf_relpath())
        os.makedirs(os.path.dirname(target), exist_ok=True)
        # Never leave a truncated file that a rerun would treat as complete
        with open(target + ".partial", "wb") as f:
            f.write(data)
        os.replace(target + ".partial", target)
        return ref

    with ThreadPoolExecutor(16) as pool:
        for ref in pool.map(get, wanted):
            report.downloaded.append(ref)
            done = len(report.downloaded)
            if done % 50 == 0 or done == len(wanted):
                print(f"[{done}/{len(wanted)}] downloaded", file=sys.stderr)
    return remaining
