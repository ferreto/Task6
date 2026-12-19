#!/usr/bin/env python3
"""Generate and store shareable /watch?id=<token> links for companies with videos.

Usage:
    python make_video_links.py [--company "ACME GmbH"] [--base-url http://localhost:8000] [--force]

The token is HMAC-SHA256(VIDEO_LINK_SECRET, str(company_id)) in hex. It is
stored in companies.link_token and printed as <base-url>/watch?id=<token>.
Re-running is idempotent: companies that already have a token are skipped
unless --force is given.
"""

import argparse
import os
import sys

import psycopg2

from link_tokens import MISSING_SECRET_MESSAGE, MissingSecretError, generate_link_token

DEFAULT_BASE_URL = "http://localhost:8000"


def db_config():
    return {
        "host": os.environ.get("DB_HOST", "localhost"),
        "port": os.environ.get("DB_PORT", "5432"),
        "dbname": os.environ.get("DB_NAME", "videos"),
        "user": os.environ.get("DB_USER", "video_user"),
        "password": os.environ.get("DB_PASSWORD", "video_pass"),
    }


def build_parser():
    parser = argparse.ArgumentParser(
        description="Generate and store shareable /watch?id=<token> links "
        "for companies that have an uploaded video."
    )
    parser.add_argument(
        "--company",
        help="only generate a link for this exact company_name",
    )
    parser.add_argument(
        "--base-url",
        help="externally reachable base URL used when printing links "
        "(default: $VIDEO_BASE_URL or %s)" % DEFAULT_BASE_URL,
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="regenerate link tokens even when the company already has one",
    )
    return parser


def select_companies(cur, company=None, force=False):
    query = """
        SELECT c.id, c.company_name
        FROM companies c
        JOIN videos v ON v.company_name = c.company_name
    """
    conditions = []
    params = []
    if company:
        conditions.append("c.company_name = %s")
        params.append(company)
    if not force:
        conditions.append("c.link_token IS NULL")
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY c.id"
    cur.execute(query, tuple(params))
    return cur.fetchall()


def run(company=None, base_url=None, force=False, secret=None):
    """Generate, store and print links. Returns the number of links generated."""
    secret = secret if secret is not None else os.environ.get("VIDEO_LINK_SECRET", "")
    if not secret:
        raise MissingSecretError(MISSING_SECRET_MESSAGE)

    base = (
        base_url
        or os.environ.get("VIDEO_BASE_URL")
        or DEFAULT_BASE_URL
    ).rstrip("/")

    connection = psycopg2.connect(**db_config())
    try:
        generated = 0
        with connection.cursor() as cur:
            for company_id, company_name in select_companies(cur, company, force):
                token = generate_link_token(company_id, secret)
                cur.execute(
                    "UPDATE companies SET link_token = %s WHERE id = %s",
                    (token, company_id),
                )
                print(f"{company_name}: {base}/watch?id={token}")
                generated += 1
        connection.commit()
        return generated
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        generated = run(
            company=args.company,
            base_url=args.base_url,
            force=args.force,
        )
    except MissingSecretError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except psycopg2.Error as exc:
        print(f"error: database error: {exc}", file=sys.stderr)
        return 1

    if generated == 0:
        print(
            "No companies updated (no matching company with a video, or all "
            "already have a link; use --force to regenerate).",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
