"""Build Volatility 3 symbol tables (ISF) for a Windows build.

Volatility needs an ISF file matching the exact PDB GUID/age of the kernel
(and of tcpip/cryptdll for some plugins) in the memory image. When it has none,
it downloads the PDB from Microsoft and converts it - impossible on an
airgapped analysis box. Our manifests already list those GUIDs for every
build, so the pack can be built ahead of time on a connected machine.

Refs come either from one build's manifest (`select`) or, for every build at
once, from the site's volatility.json (`load_all` + `select_all`): reading all
the manifests instead would mean downloading over 1 GB of them. Only PDBs
outside that default set are worth that cost (`scan_builds`).

Download and conversion are injected (`build_pack`) so the logic is testable
without pdblister or volatility3.
"""

import lzma
import os
import sys
import tempfile
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from pathlib import Path

from winsyms.net import fetch

VOLATILITY_URL = "https://erezamihud.github.io/WindowsSymbolsByVersion/volatility.json"

INSTALL_HINT = (
    'volatility3 is required for this command. Install it with: pip install "winsyms[volatility]"'
)

# Every PDB volatility3's plugins need by name. ntkrnlmp: x64 kernel, ntkrpamp:
# x86 PAE kernel, tcpip: windows.netstat, cryptdll: windows.skeleton_key_check.
# Not win32k: the GUI plugins use tables bundled with volatility3.
# code/gen_docs_index.py publishes volatility.json for the same set.
VOLATILITY_PDBS = (
    "ntkrnlmp.pdb",
    "ntkrpamp.pdb",
    "tcpip.pdb",
    "cryptdll.pdb",
)


# All builds together are many GB of PDBs; deleting them batch by batch keeps the
# temp store under ~1 GB and makes an interrupted run resumable.
BATCH_SIZE = 64


class UnsupportedPdb(Exception):
    """volatility3 itself cannot parse this PDB, so no tool can give it an ISF."""


@dataclass(frozen=True)
class PdbRef:
    name: str
    # symbol-server key: 32 hex GUID chars followed by the age in hex
    key: str

    @property
    def guid(self):
        return self.key[:32].upper()

    @property
    def age(self):
        return int(self.key[32:], 16)

    @property
    def isf_key(self):
        """Path inside a symbols directory, with forward slashes on every OS."""
        # Volatility's lookup key is <pdb>/<GUID>-<age> with a decimal age
        return f"windows/{self.name}/{self.guid}-{self.age}.json.xz"

    def isf_relpath(self):
        return os.path.join(*self.isf_key.split("/"))

    def store_path(self, store_dir):
        return os.path.join(store_dir, self.name, self.key, self.name)


@dataclass
class Report:
    downloaded: list = field(default_factory=list)
    converted: list = field(default_factory=list)
    existing: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    unsupported: list = field(default_factory=list)  # (PdbRef, reason)
    failed: list = field(default_factory=list)  # (PdbRef, exception)


def select(manifest_text, names=VOLATILITY_PDBS):
    """Return the deduped PdbRefs in manifest_text whose pdb name is in names."""
    wanted = {n.lower() for n in names}
    refs = set()
    for line in manifest_text.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2 or not parts[0]:
            continue
        name, key = parts[0], parts[1]
        if name.lower() in wanted and len(key) > 32:
            refs.add(PdbRef(name, key))
    return sorted(refs, key=lambda r: (r.name.lower(), r.key))


def load_all():
    """Fetch the published list of every build's Volatility PDBs."""
    return fetch(VOLATILITY_URL).json()


def select_all(index, arch=None):
    """Return the PdbRefs of every build in index (the parsed volatility.json)."""
    return [PdbRef(p["pdb"], p["guid"]) for p in index["pdbs"] if arch is None or arch in p["arch"]]


def scan_builds(entries, names, fetch):
    """Return the deduped PdbRefs named in names from every build's manifest.

    fetch(entry) must return one build's manifest text.
    """
    refs = set()
    with ThreadPoolExecutor(16) as pool:
        for found in pool.map(lambda entry: select(fetch(entry), names), entries):
            refs.update(found)
    return sorted(refs, key=lambda r: (r.name.lower(), r.key))


def _convert_one(convert, pdb_path, out_path, pdb_name):
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    # Convert to a temp name so a crash never leaves a truncated ISF that
    # later runs would treat as "already built"
    partial = out_path + ".partial"
    try:
        convert(pdb_path, partial, pdb_name)
        os.replace(partial, out_path)
    finally:
        Path(partial).unlink(missing_ok=True)


def _build_batch(batch, out_dir, download, convert, submit, report):
    with tempfile.TemporaryDirectory(prefix="winsyms-pdbs-") as store:
        download("".join(f"{r.name},{r.key},1\n" for r in batch), store)
        pending = []
        for ref in batch:
            pdb_path = ref.store_path(store)
            if not os.path.isfile(pdb_path):
                report.missing.append(ref)
                continue
            out_path = os.path.join(out_dir, ref.isf_relpath())
            pending.append((ref, submit(_convert_one, convert, pdb_path, out_path, ref.name)))
        for ref, future in pending:
            try:
                future.result()
            except UnsupportedPdb as e:
                report.unsupported.append((ref, e))
            except BrokenProcessPool as e:
                raise SystemExit(
                    "error: a conversion process died, probably out of memory; "
                    "rerun with a lower --jobs to continue where this stopped"
                ) from e
            except Exception as e:  # one bad PDB must not sink the whole pack
                print(f"error: converting {ref.name} ({ref.key}) failed: {e!r}", file=sys.stderr)
                report.failed.append((ref, e))
            else:
                report.converted.append(ref)


def build_pack(refs, out_dir, download, convert, jobs=1, batch_size=BATCH_SIZE, report=None):
    """Write an ISF file under out_dir for every ref, skipping ones already there.

    download(manifest_text, store_dir) must fetch the PDBs into a symbol-server
    layout; convert(pdb_path, out_path, pdb_name) must write one ISF file, and be
    picklable when jobs > 1.
    """
    report = report or Report()
    todo = []
    for ref in refs:
        if os.path.exists(os.path.join(out_dir, ref.isf_relpath())):
            report.existing.append(ref)
        else:
            todo.append(ref)

    # Processes, not threads: the conversion is pure Python and CPU-bound
    pool = ProcessPoolExecutor(jobs) if jobs > 1 and todo else None
    try:
        for start in range(0, len(todo), batch_size):
            batch = todo[start : start + batch_size]
            submit = pool.submit if pool else _run_now
            _build_batch(batch, out_dir, download, convert, submit, report)
            print(f"[{start + len(batch)}/{len(todo)}] symbol files processed", file=sys.stderr)
    finally:
        if pool:
            pool.shutdown(cancel_futures=True)
    return report


def _run_now(fn, *args):
    future = Future()
    try:
        future.set_result(fn(*args))
    except Exception as e:
        future.set_exception(e)
    return future


def require_volatility():
    """Fail fast, before any download, when volatility3 isn't installed."""
    try:
        import volatility3  # noqa: F401
    except ImportError as e:
        raise SystemExit(f"error: {INSTALL_HINT}") from e


def convert_with_volatility(pdb_path, out_path, pdb_name):
    """Convert one PDB to an xz-compressed ISF file, exactly as volatility3's
    own pdbconv.py does when it downloads a missing symbol table."""
    import json
    from urllib import request

    from volatility3.framework import contexts
    from volatility3.framework.symbols.windows.pdbconv import PdbReader

    location = "file:" + request.pathname2url(os.path.abspath(pdb_path))
    reader = PdbReader(contexts.Context(), location, database_name=pdb_name)
    try:
        data = json.dumps(reader.get_json(), indent=2, sort_keys=True)
    except TypeError as e:
        # C++ type records PdbReader has no handler for
        if "Unhandled leaf_type" in str(e):
            raise UnsupportedPdb(str(e)) from e
        raise
    finally:
        # The reader's file layer keeps the PDB open (in its own cloned context);
        # on Windows that blocks deleting the temp symbol store afterwards
        layers = reader.context.layers
        for name in list(layers):
            layers[name].destroy()
    with lzma.open(out_path, "wb") as f:
        f.write(data.encode("latin-1"))
