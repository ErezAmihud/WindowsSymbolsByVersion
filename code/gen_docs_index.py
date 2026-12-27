"""mkdocs-gen-files script: render the version index from builds_state.json.

Generates:
  index.md   - the website landing page, grouped by product and sorted by build
  index.json - machine-readable mapping for scripting:
               [{uuid, title, build, arch, manifest, files?}, ...]
               `files` (the per-build path data used by the winsyms CLI for
               scope filtering) is only present for builds processed after
               the pipeline started recording binary paths.
  volatility.json - the unique Volatility-relevant PDBs of all builds, so
               `winsyms volatility` needn't download every manifest:
               {builds, pdbs: [{pdb, guid, arch: [...]}, ...]}
  badge.json - shields.io endpoint-badge schema, "<analyzed>/<available>"
               builds; powers the badge embedded in README.md and
               cli/README.md (the latter renders on the PyPI page too, so
               the count stays live without a new winsyms release).
"""

import json
import os.path
import re
import sys

import mkdocs_gen_files

# mkdocs-gen-files runs this file via runpy.run_path, which (unlike `python
# code/gen_docs_index.py`) does not put the script's own directory on
# sys.path - so the sibling code/ imports below need it added explicitly.
sys.path.insert(0, os.path.dirname(__file__))

from daily import is_wanted  # noqa: E402
from uupdump import listid  # noqa: E402

BLOB_BASE = "https://github.com/ErezAmihud/WindowsSymbolsByVersion/blob/main/manifests"
RAW_BASE = "https://raw.githubusercontent.com/ErezAmihud/WindowsSymbolsByVersion/main/manifests"

GROUPS = ["Windows 11", "Windows 10", "Windows Server", "Azure Stack HCI", "Other"]

# Keep in sync with VOLATILITY_PDBS in cli/src/winsyms/volatility.py (a test
# enforces it); the site build doesn't install the CLI, so it can't import it.
VOLATILITY_PDBS = (
    "ntkrnlmp.pdb",
    "ntkrpamp.pdb",
    "tcpip.pdb",
    "cryptdll.pdb",
)

HEADER = """\
# Windows Versions

A mapping of Windows version to a public-symbols manifest. Use your browser's
search (Ctrl+F) to find a build, or go to [uupdump](https://uupdump.net/), open
the download page of the version you want, take the `id` from the url bar and
download `manifests/<id>.manifest` from the
[repo](https://github.com/ErezAmihud/WindowsSymbolsByVersion).

A machine-readable version of this page is available at [index.json](index.json).

NOTE - many pdbs listed in a manifest are not on the Microsoft symbol server,
that is expected: the manifest lists every pdb referenced by the windows image.
"""


def group_of(title: str) -> str:
    lowered = title.lower()
    for group in GROUPS[:-1]:
        if group.lower() in lowered:
            return group
    return "Other"


def build_sort_key(build: str):
    try:
        return tuple(int(part) for part in build.split("."))
    except ValueError:
        return (0,)


def count_available():
    """Live count of uupdump builds still in the pipeline's scope.

    ponytail: skips daily.py's en-us listlangs check (one HTTP request per
    candidate build) - too costly here, this is a display metric, not a
    processing gate.
    """
    return sum(1 for build in listid() if is_wanted(build, processed=set()))


def volatility_index(done, manifests_dir="manifests"):
    # One regex pass per file: splitting >1 GB of manifests into lines is slow
    names = "|".join(re.escape(n) for n in VOLATILITY_PDBS)
    pattern = re.compile(rf"^({names}),([0-9a-f]{{33,}}),", re.IGNORECASE | re.MULTILINE)
    arches = {}
    for e in done:
        with open(f"{manifests_dir}/{e['uuid']}.manifest", encoding="utf-8", errors="replace") as f:
            for ref in pattern.findall(f.read()):
                arches.setdefault(ref, set()).add(e["arch"])
    return {
        "builds": len(done),
        "pdbs": [
            {"pdb": pdb, "guid": guid, "arch": sorted(arch)}
            for (pdb, guid), arch in sorted(arches.items())
        ],
    }


def main():
    with open("builds_state.json") as f:
        state = json.load(f)
    # done builds without a manifest on disk were purged (2026-07: everything
    # before per-build path data); they stay in the state so the pipeline
    # never reprocesses them, but are not listed on the site.
    done = [
        {
            "uuid": uuid,
            "title": info["title"],
            "build": info["build"],
            "arch": info["arch"],
        }
        for uuid, info in state["builds"].items()
        if info["status"] == "done" and os.path.exists(f"manifests/{uuid}.manifest")
    ]

    with mkdocs_gen_files.open("index.md", "w") as f:
        f.write(HEADER)
        for group in GROUPS:
            entries = sorted(
                (e for e in done if group_of(e["title"]) == group),
                key=lambda e: (build_sort_key(e["build"]), e["arch"]),
                reverse=True,
            )
            if not entries:
                continue
            f.write(f"\n## {group}\n\n")
            f.write("| Version | Build | Arch | Manifest |\n|---|---|---|---|\n")
            for e in entries:
                f.write(
                    f"| {e['title']} | {e['build']} | {e['arch']} "
                    f"| [download]({BLOB_BASE}/{e['uuid']}.manifest) |\n"
                )

    def index_entry(e):
        entry = {**e, "manifest": f"{RAW_BASE}/{e['uuid']}.manifest"}
        if os.path.exists(f"manifests/{e['uuid']}.files.json"):
            entry["files"] = f"{RAW_BASE}/{e['uuid']}.files.json"
        return entry

    with mkdocs_gen_files.open("index.json", "w") as f:
        json.dump([index_entry(e) for e in done], f, indent=1)

    with mkdocs_gen_files.open("volatility.json", "w") as f:
        json.dump(volatility_index(done), f)

    try:
        available = count_available()
    except Exception as e:
        # transient uupdump outage must not break the docs deploy; leave the
        # previously published badge.json in place on gh-pages.
        print(f"badge.json skipped, uupdump listid failed: {e}", file=sys.stderr)
        return

    with mkdocs_gen_files.open("badge.json", "w") as f:
        json.dump(
            {
                "schemaVersion": 1,
                "label": "builds analyzed",
                "message": f"{len(state['builds'])}/{available}",
                "color": "blue",
            },
            f,
        )


main()
