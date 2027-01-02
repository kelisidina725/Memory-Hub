#!/usr/bin/env python3
"""Import active Magpie memories into memory-hub.

Sources (auto-detected, first hit wins):
  1. current magpie memorysql DB: <magpie>/memorysql/memory.db
  2. legacy file store:           <magpie>/memory/index.json
<magpie> defaults to $MAGPIE_HOME or ~/.config/magpie.

Usage: python import_magpie.py [--db memory.db] [--index index.json]
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hub  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="Import magpie memories into memory-hub")
    ap.add_argument("--db", default=None, help="path to magpie memorysql memory.db")
    ap.add_argument("--index", default=None, help="path to legacy magpie memory/index.json")
    args = ap.parse_args()
    hub.init_db()
    res = hub.import_from_magpie(db_path=args.db, index_path=args.index)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
