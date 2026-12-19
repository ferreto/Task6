#!/usr/bin/env python3
"""Seed the Task 6 stack with demo companies and previously recorded videos.

Imports the company CSVs through POST /upload_companies and uploads the
Task 1 / Task 5 recordings through POST /upload, so the data lands in the
running Apache + mod_wsgi + Flask + PostgreSQL stack exactly like it did in
the earlier tasks.
"""

import argparse
import os
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = BASE_DIR / "uploads"

COMPANY_CSVS = (
    DATA_DIR / "companies.csv",
    DATA_DIR / "companies_batch.csv",
    DATA_DIR / "companies_legacy.csv",
)

# (company_name, file) pairs in chronological order; later uploads replace
# earlier ones for the same company, matching the Task 5 workflow.
VIDEOS = (
    ("Barolo & Champagne GbR", "1796151917675_Barolo _ Champagne GbR.webm"),
    ("nutrimmun GmbH", "1796294929907_nutrimmun GmbH__1.webm"),
    ("nutrimmun GmbH", "1796296122709_nutrimmun GmbH__1.webm"),
    ("absaugwelt24.de", "1797284554023_absaugwelt24_de__12.webm"),
    ("abo.haz.de", "1797284701164_abo_haz_de__10.webm"),
    ("aerosus.de", "1797287857818_aerosus_de__13.webm"),
    ("abakusmusik.de", "1797287961806_abakusmusik_de__7.webm"),
    ("abo.nz.de", "1797288050392_abo_nz_de__8.webm"),
    ("4boarder.de", "1797288557626_4boarder_de__11.webm"),
    ("50-ml.de", "1797328434478_50-ml_de__6.webm"),
    ("Acme Corp", "Acme Corp.webm"),
    ("Globex", "Globex.webm"),
)


def wait_for_service(base_url, wait_seconds):
    deadline = time.monotonic() + max(wait_seconds, 0.0)
    while True:
        try:
            response = requests.get(f"{base_url}/videos", timeout=5)
            if response.status_code == 200:
                return True
        except requests.RequestException:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Import demo companies and upload the recorded videos."
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("VIDEO_BASE_URL", "http://localhost:8000"),
        help="web service base URL (default: $VIDEO_BASE_URL or http://localhost:8000)",
    )
    parser.add_argument(
        "--wait",
        type=float,
        default=120.0,
        help="seconds to wait for the web service to become ready (default: 120)",
    )
    args = parser.parse_args(argv)
    base_url = args.base_url.rstrip("/")

    if not wait_for_service(base_url, args.wait):
        print(f"error: web service at {base_url} is not ready", file=sys.stderr)
        return 1

    for csv_path in COMPANY_CSVS:
        if not csv_path.is_file():
            print(f"error: missing {csv_path}", file=sys.stderr)
            return 1
        with csv_path.open("rb") as handle:
            response = requests.post(
                f"{base_url}/upload_companies",
                files={"file": (csv_path.name, handle, "text/csv")},
                timeout=60,
            )
        if response.status_code != 200:
            print(
                f"error: importing {csv_path.name} failed "
                f"({response.status_code}): {response.text}",
                file=sys.stderr,
            )
            return 1
        print(f"{csv_path.name}: {response.json()}")

    for company_name, filename in VIDEOS:
        path = UPLOAD_DIR / filename
        if not path.is_file():
            print(f"error: missing {path}", file=sys.stderr)
            return 1
        with path.open("rb") as handle:
            response = requests.post(
                f"{base_url}/upload",
                data={"company_name": company_name},
                files={"file": (filename, handle, "video/webm")},
                timeout=300,
            )
        if response.status_code != 200:
            print(
                f"error: uploading {filename} failed "
                f"({response.status_code}): {response.text}",
                file=sys.stderr,
            )
            return 1
        print(f"{company_name}: {response.json()['video_url']}")

    print("Done. Run make_video_links.py next to generate shareable links.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
