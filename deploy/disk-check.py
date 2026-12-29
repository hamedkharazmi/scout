"""Write a warning when Scout's root volume is low on space."""

import argparse
import shutil


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minimum-mib", type=int, default=500)
    args = parser.parse_args()
    if args.minimum_mib < 1:
        parser.error("the disk warning threshold must be positive")
    mib = 1024 * 1024
    available = shutil.disk_usage("/").free
    if available <= args.minimum_mib * mib:
        print(f"Scout disk warning: / has {available // mib} MiB free (threshold {args.minimum_mib} MiB).")


if __name__ == "__main__":
    main()
