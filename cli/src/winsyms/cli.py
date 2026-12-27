"""winsyms - download the public PDB symbols of a specific Windows release."""

import argparse
import os
import sys

from winsyms import __version__, index, manifest, pdblister, prebuilt, volatility

DEFAULT_SERVER = "https://msdl.microsoft.com/download/symbols"


def _add_index_args(parser):
    parser.add_argument(
        "--index",
        metavar="FILE",
        help="use a local index.json instead of downloading (airgap)",
    )
    parser.add_argument(
        "--arch", help="only consider builds of this architecture (e.g. amd64, x86)"
    )


def _print_entries(entries, file=sys.stdout):
    print(f"{'BUILD':<16} {'ARCH':<6} {'PATHS':<5} {'UUID':<36} TITLE", file=file)
    for e in sorted(entries, key=lambda e: (e["build"], e["arch"])):
        paths = "yes" if "files" in e else "no"
        print(
            f"{e['build']:<16} {e['arch']:<6} {paths:<5} {e['uuid']:<36} {e['title']}",
            file=file,
        )


def _resolve_one(args):
    entries = index.load_index(args.index)
    matches = index.resolve(entries, args.query, args.arch)
    if not matches:
        raise SystemExit(f"error: no build matches {args.query!r}; try `winsyms list`")
    if len(matches) > 1:
        _print_entries(matches, file=sys.stderr)
        raise SystemExit(
            f"error: {args.query!r} matches {len(matches)} builds; "
            "narrow with --arch, the full build number or the uuid"
        )
    return matches[0]


def cmd_update(args):
    entries = index.load_index(force_refresh=True)
    print(f"index refreshed: {len(entries)} builds")


def cmd_list(args):
    entries = index.load_index(args.index)
    if args.query:
        entries = index.resolve(entries, args.query, args.arch)
    elif args.arch:
        entries = [e for e in entries if e["arch"] == args.arch]
    if not entries:
        raise SystemExit(f"error: no build matches {args.query!r}")
    _print_entries(entries)


def cmd_get(args):
    if args.path_prefix is not None:
        prefix = args.path_prefix
    elif args.scope == "system32":
        prefix = manifest.SYSTEM32_PREFIX
    else:
        prefix = None

    entry = _resolve_one(args)
    print(
        f"selected: {entry['title']} [{entry['arch']}] ({entry['uuid']})",
        file=sys.stderr,
    )
    text = manifest.build_manifest(entry, prefix).replace("\r\n", "\n")
    if not text:
        raise SystemExit(f"error: no pdb entries match path prefix {prefix!r} in this build")

    if args.manifest_only:
        out_file = args.out or "manifest"
        with open(out_file, "w") as f:
            f.write(text)
        print(f"wrote {len(text.splitlines())} manifest lines to {out_file}")
        return

    binary = pdblister.find_pdblister(args.pdblister)
    out_dir = pdblister.run_download(binary, text, args.out or "symbols", args.server)
    print(f"symbols downloaded to {out_dir}")


def _volatility_refs(args, extra):
    """The PDBs to convert: the default set plus extra, of one build or of all."""
    if args.query is not None:
        entry = _resolve_one(args)
        print(
            f"selected: {entry['title']} [{entry['arch']}] ({entry['uuid']})",
            file=sys.stderr,
        )
        # The full manifest, not files.json, so this works for pre-path-data builds too
        text = manifest.build_manifest(entry, None)
        return volatility.select(text, [*volatility.VOLATILITY_PDBS, *extra])

    if args.index:
        raise SystemExit("error: --index only applies when a build is named")
    published = volatility.load_all()
    refs = volatility.select_all(published, args.arch)
    if extra:
        entries = [e for e in index.load_index() if args.arch in (None, e["arch"])]
        print(
            f"looking up {', '.join(extra)} in {len(entries)} manifests (a few minutes)...",
            file=sys.stderr,
        )
        refs += volatility.scan_builds(
            entries, extra, fetch=lambda entry: manifest.build_manifest(entry, None)
        )
    print(
        f"selected: all {published['builds']} builds, {len(refs)} unique symbol files",
        file=sys.stderr,
    )
    return refs


def _extra_pdbs(names):
    """Normalize --pdb values: "ntdll" and "ntdll.pdb" both work, defaults are dropped."""
    lowered = [n.lower() for n in names or []]
    full = [n if n.endswith(".pdb") else n + ".pdb" for n in lowered]
    return [n for n in dict.fromkeys(full) if n not in volatility.VOLATILITY_PDBS]


def _convert_locally(refs, args, report):
    print(
        f"{len(refs)} symbol files to convert on this machine (up to a minute each); "
        "stop any time and rerun to continue",
        file=sys.stderr,
    )
    volatility.require_volatility()
    binary = pdblister.find_pdblister(args.pdblister)
    volatility.build_pack(
        refs,
        args.out,
        download=lambda text, store: pdblister.run_download(binary, text, store, args.server),
        convert=volatility.convert_with_volatility,
        jobs=args.jobs,
        report=report,
    )


def cmd_volatility(args):
    extra = _extra_pdbs(args.pdb)
    refs = _volatility_refs(args, extra)
    # Checked before the long run, so a typo doesn't surface hours later
    unknown = set(extra) - {r.name.lower() for r in refs}
    if unknown:
        raise SystemExit(f"error: {', '.join(sorted(unknown))} not found in the selected build(s)")
    if not refs:
        raise SystemExit("error: no Volatility symbol files found for this selection")

    report = volatility.Report()
    if not args.convert:
        refs = prebuilt.download(prebuilt.load(), refs, args.out, report)
    if refs:
        _convert_locally(refs, args, report)

    for ref in report.missing:
        print(f"warning: {ref.name} ({ref.key}) is not on the symbol server", file=sys.stderr)
    print(
        f"{len(report.downloaded)} downloaded, {len(report.converted)} converted, "
        f"{len(report.existing)} already present, "
        f"{len(report.missing)} not public, {len(report.unsupported)} not supported by "
        f"volatility3, {len(report.failed)} failed -> {args.out}"
    )
    usable = report.downloaded or report.converted or report.existing
    if usable:
        print(f"use with: vol -s {args.out} -f <memory image> windows.info")
    if report.failed or not usable:
        raise SystemExit(1)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="winsyms",
        description="Download the public PDB symbols of a specific Windows release. "
        "Data comes from the WindowsSymbolsByVersion project; the actual "
        "symbol download is done by the external pdblister tool.",
    )
    parser.add_argument("--version", action="version", version=f"winsyms {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_update = sub.add_parser("update", help="force-refresh the cached build index")
    p_update.set_defaults(func=cmd_update)

    p_list = sub.add_parser("list", help="list known builds, optionally filtered")
    p_list.add_argument("query", nargs="?", help="uuid, build number or title substring")
    _add_index_args(p_list)
    p_list.set_defaults(func=cmd_list)

    p_get = sub.add_parser("get", help="download the symbols of one build")
    p_get.add_argument("query", help="uuid, build number (e.g. 26100.1297) or title substring")
    p_get.add_argument(
        "--scope",
        choices=["all", "system32"],
        default="all",
        help="which binaries to cover (default: all)",
    )
    p_get.add_argument(
        "--path-prefix",
        metavar="P",
        help="cover only binaries under this path inside the image (overrides --scope)",
    )
    p_get.add_argument(
        "--out",
        metavar="PATH",
        help="symbol output directory (default: ./symbols); with --manifest-only, "
        "the manifest file path (default: ./manifest)",
    )
    p_get.add_argument(
        "--server",
        default=DEFAULT_SERVER,
        help=f"symbol server URL (default: {DEFAULT_SERVER})",
    )
    p_get.add_argument(
        "--manifest-only",
        action="store_true",
        help="only write the manifest file, do not run pdblister "
        "(airgap: fetch here, download inside)",
    )
    p_get.add_argument(
        "--pdblister",
        metavar="PATH",
        help="pdblister binary (default: $WINSYMS_PDBLISTER or PATH lookup)",
    )
    _add_index_args(p_get)
    p_get.set_defaults(func=cmd_get)

    p_vol = sub.add_parser(
        "volatility",
        help="get Volatility 3 symbol tables (ISF) for every build, or just one",
        description="Download ready-made Volatility 3 symbol tables of the kernel, tcpip "
        "and cryptdll of every known build (or only the one you name), for `vol -s DIR`. "
        "Rerun to resume or to add new builds. Run it on a connected machine and copy DIR "
        "to an airgapped one. Tables that aren't published, such as --pdb extras, are "
        "converted on this machine, which needs pdblister and "
        'pip install "winsyms[volatility]".',
    )
    p_vol.add_argument(
        "query",
        nargs="?",
        help="only this build: uuid, build number (e.g. 26100.1297) or title substring "
        "(default: all builds)",
    )
    p_vol.add_argument(
        "--out",
        metavar="DIR",
        default="volatility-symbols",
        help="symbols directory to create or extend (default: ./volatility-symbols)",
    )
    p_vol.add_argument(
        "--pdb",
        action="append",
        metavar="NAME",
        help="also convert this pdb, e.g. ntdll (repeatable; always included: "
        f"{', '.join(volatility.VOLATILITY_PDBS)})",
    )
    p_vol.add_argument(
        "--server",
        default=DEFAULT_SERVER,
        help=f"symbol server URL (default: {DEFAULT_SERVER})",
    )
    p_vol.add_argument(
        "--pdblister",
        metavar="PATH",
        help="pdblister binary (default: $WINSYMS_PDBLISTER or PATH lookup)",
    )
    p_vol.add_argument(
        "--convert",
        action="store_true",
        help="convert everything on this machine instead of downloading ready-made tables",
    )
    p_vol.add_argument(
        "--jobs",
        type=int,
        default=os.cpu_count() or 1,
        metavar="N",
        help="parallel conversions (default: number of CPUs)",
    )
    _add_index_args(p_vol)
    p_vol.set_defaults(func=cmd_volatility)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
