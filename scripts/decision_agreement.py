"""Read-only private weekly agreement report; outputs aggregate counts and rates."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from sqlalchemy import create_engine
from sqlalchemy.engine import URL

from audit.agreement import weekly
from audit.config import Settings, database_backend
from audit.db import SCHEMA_VERSION, get_version


def report_engine(database_url):
    """Open existing SQLite files read-only; never construct a migrating Store."""
    url = database_backend(database_url)
    if url.get_backend_name() == "sqlite":
        if not url.database or url.database == ":memory:":
            raise ValueError("Expected an existing database")
        url = URL.create("sqlite", database=Path(url.database).resolve().as_uri(),
                         query={"mode": "ro", "uri": "true"})
    return create_engine(url, hide_parameters=True)


def plain_text(report):
    for label, summary in [
        *((item["since"][:10], item) for item in report["weeks"]),
        ("Total", report["total"]),
    ]:
        print(f"{label}: articles={summary['articles']}")
        for key in ("matrix", "by_check", "missed", "discarded_alerts", "unaudited"):
            print(f"  {key}: {json.dumps(summary[key], sort_keys=True)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weeks", type=int, default=8)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.weeks < 1:
        print("Weeks must be positive", file=sys.stderr)
        return 2
    engine = None
    try:
        engine = report_engine(Settings.from_env().database_url)
        with engine.connect() as connection:
            # Set the snapshot before the schema read starts a transaction.
            if connection.dialect.name == "postgresql":
                connection.execution_options(isolation_level="REPEATABLE READ")
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            if get_version(connection) != SCHEMA_VERSION:
                print("Restart the service on this version first", file=sys.stderr)
                return 2
            result = weekly(connection, weeks=args.weeks, now=datetime.now(timezone.utc))
        if args.json:
            print(json.dumps(result, sort_keys=True))
        else:
            plain_text(result)
        return 0
    except Exception:
        print("Agreement report unavailable; check database and service version", file=sys.stderr)
        return 2
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
