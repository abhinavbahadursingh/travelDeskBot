"""Load the curated packages into ops_packages (create, or update by slug).

  python scripts/seed_packages.py              upsert everything in traveldesk.packages_seed
  python scripts/seed_packages.py --delete S   delete the package with slug S
  python scripts/seed_packages.py --list       show what's in the table

Run `alembic upgrade head` first (migration 0008 adds the table). This is the
admin create/update for Phase 1; an admin page can call the same functions later.
"""

from __future__ import annotations

import argparse
import sys

from traveldesk import packages
from traveldesk.packages_seed import SEED


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--delete", metavar="SLUG", help="delete this package")
    ap.add_argument("--list", action="store_true", help="list the packages in the table")
    args = ap.parse_args(argv)

    if args.delete:
        if not packages.delete(args.delete):
            print(f"No package {args.delete!r}.", file=sys.stderr)
            return 1
        print(f"Deleted {args.delete}.")
        return 0
    if args.list:
        today = packages._today()
        for row in packages._rows(active_only=False):  # inactive ones too: this is the admin view
            p = packages.public(row, today)
            note = "" if p["season"]["inSeason"] else f"  (opens in {p['season']['opensIn']})"
            if not row.is_active:
                note += "  (inactive)"
            print(f"{p['slug']:45} {p['type']:10} {p['nights']:>2} nights{note}")
        return 0

    errors = 0
    for item in SEED:
        try:
            slug, created = packages.upsert(item)
        except packages.PackageError as e:
            print(f"{item.get('slug', '?')}: {e}", file=sys.stderr)
            errors += 1
            continue
        print(("Created " if created else "Updated ") + slug)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
