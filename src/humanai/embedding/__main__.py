"""`python -m humanai.embedding provision [--all] [--root R]`: download pinned models, verify SHA-256."""
import argparse
import sys
from pathlib import Path

from humanai.embedding import EmbeddingUnavailable, provision
from humanai.settings import load


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):  # piped stdout uses the ANSI codepage; data paths may be Unicode
        stream.reconfigure(encoding="utf-8", errors="replace")
    ap =argparse.ArgumentParser(prog="python -m humanai.embedding")
    ap.add_argument("--root", type=Path)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("provision", help="download the active model (or --all configured models)")
    p.add_argument("--all", action="store_true")
    a = ap.parse_args(argv)
    s, layout = load(a.root)
    names = list(s.embedding.models) if a.all else [s.embedding.active]
    try:
        for n in names:
            m = s.embedding.models[n]
            print(f"{n}: {m.repo}@{m.revision} ({m.license})")
            print(f"  -> {provision(s, layout, n)}")
    except EmbeddingUnavailable as e:
        print(f"provision failed: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
