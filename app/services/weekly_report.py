"""Private revision storage and the SSH publisher for the owner's weekly report."""

import argparse
import asyncio
import base64
import hashlib
import json
import re
import shlex
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

MAX_BYTES = 2 * 1024 * 1024
SHA256 = re.compile(r"[a-f0-9]{64}\Z")
REPORT_HEADER_TAGS = {"html", "head", "title", "meta", "style", "script", "noscript", "template"}
REPORT_NAVIGATION = (
    '<div role="navigation" aria-label="Cognitive Core" style="padding:8px 16px">'
    '<a href="/" style="display:inline-flex;align-items:center;min-height:44px;padding:0 12px;'
    'border:1px solid currentColor;border-radius:8px;color:inherit;font-weight:600;'
    'text-decoration:underline;text-underline-offset:3px">На главную</a></div>'
)
PRIVATE_OWNER = """
    SELECT a.user_id FROM core_private.permit p
    JOIN accounts a ON lower(a.email) = p.email
    WHERE p.primary_owner AND a.is_admin AND a.email_verified AND a.deleted_at IS NULL
    LIMIT 2
"""


async def private_owner(conn):
    if not await conn.fetchval("SELECT to_regclass('core_private.permit') IS NOT NULL"):
        return None
    rows = await conn.fetch(PRIVATE_OWNER)
    return rows[0]["user_id"] if len(rows) == 1 else None


class ReportMarkup(HTMLParser):
    """Collect hashes from approved markup and check the report's link contract."""

    def __init__(self):
        super().__init__()
        self.hashes: dict[str, set[str]] = {"script": set(), "style": set()}
        self.raw_block: str | None = None
        self.template_depth = 0
        self.body_position: tuple[int, int] | None = None
        self.content_position: tuple[int, int] | None = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if len(attributes) != len(attrs):
            raise ValueError(f"duplicate attribute on {tag}")
        if tag in {"base", "form", "iframe", "frame", "frameset", "object", "embed", "portal", "link"}:
            raise ValueError(f"{tag} is not allowed in a standalone report")
        if tag == "meta" and "http-equiv" in attributes:
            raise ValueError("meta http-equiv is not allowed")
        if any(name.startswith("on") or name in {"ping", "srcdoc", "srcset"} for name in attributes):
            raise ValueError(f"an active attribute on {tag} is not allowed")
        if "src" in attributes and (tag != "img" or not (attributes["src"] or "").startswith("data:image/")):
            raise ValueError("only embedded data images are allowed")
        if tag in {"a", "area"}:
            href = attributes.get("href") or attributes.get("xlink:href") or ""
            if href and not href.startswith("#"):
                url = urlsplit(href)
                rel = set((attributes.get("rel") or "").lower().split())
                if (url.scheme != "https" or not url.hostname or url.username is not None
                        or "\\" in href or attributes.get("target") != "_blank"
                        or not {"noopener", "noreferrer"} <= rel or "opener" in rel):
                    raise ValueError("source links must use HTTPS and target=_blank rel='noopener noreferrer'")
        if tag in self.hashes:
            self.raw_block = tag
        if tag == "template":
            self.template_depth += 1
        # Template children are validated and hashed, but are not part of the visible document.
        if self.template_depth:
            return
        if tag == "body" and self.body_position is None:
            line, column = self.getpos()
            opening = self.get_starttag_text().split("\n")
            line += len(opening) - 1
            column = (column if len(opening) == 1 else 0) + len(opening[-1])
            self.body_position = line, column
        if self.content_position is None and tag not in REPORT_HEADER_TAGS:
            self.content_position = self.getpos()

    def handle_endtag(self, tag):
        if tag == self.raw_block:
            self.raw_block = None
        if tag == "template" and self.template_depth:
            self.template_depth -= 1

    def handle_data(self, data):
        if self.raw_block:
            digest = base64.b64encode(hashlib.sha256(data.encode("utf-8")).digest()).decode("ascii")
            self.hashes[self.raw_block].add(f"'sha256-{digest}'")


def parse_report(document: bytes) -> tuple[str, ReportMarkup]:
    if not document or len(document) > MAX_BYTES:
        raise ValueError("report must be between 1 byte and 2 MiB")
    markup = document.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    if not re.match(r"\s*<!doctype html\s*>", markup, re.IGNORECASE):
        raise ValueError("report must be a complete UTF-8 HTML document starting with <!doctype html>")
    parser = ReportMarkup()
    parser.feed(markup)
    parser.close()
    if parser.raw_block:
        raise ValueError(f"unclosed {parser.raw_block} block")
    if sum(map(len, parser.hashes.values())) > 32:
        raise ValueError("report has too many separate script or style blocks")
    return markup, parser


def policy_for_report(parser: ReportMarkup) -> str:
    script = " ".join(sorted(parser.hashes["script"])) or "'none'"
    style = " ".join(sorted(parser.hashes["style"])) or "'none'"
    return (
        "sandbox allow-scripts allow-popups; default-src 'none'; "
        f"script-src {script}; script-src-attr 'none'; style-src {style}; style-src-attr 'unsafe-inline'; "
        "img-src data:; connect-src 'none'; worker-src 'none'; form-action 'none'; "
        "frame-ancestors 'none'; base-uri 'none'"
    )


def report_policy(document: bytes) -> str:
    _, parser = parse_report(document)
    return policy_for_report(parser)


def render_report(document: bytes) -> tuple[str, str]:
    # Validate the stored HTML before adding the site's own fixed navigation.
    markup, parser = parse_report(document)
    position = len(markup)
    navigation_position = parser.body_position or parser.content_position
    if navigation_position:
        line, column = navigation_position
        position = sum(len(part) + 1 for part in markup.split("\n", line - 1)[:-1]) + column
    return markup[:position] + REPORT_NAVIGATION + markup[position:], policy_for_report(parser)


def approved_report(document: bytes, expected: str) -> None:
    if hashlib.sha256(document).hexdigest() != expected:
        raise ValueError("file SHA-256 differs from the approved SHA-256")
    report_policy(document)


async def active_revision(conn, owner, *, content=False):
    projection = "sha256, document" if content else "sha256"
    return await conn.fetchrow(
        f"SELECT {projection} FROM weekly_report_revisions WHERE active AND owner_user_id = $1", owner,
    )


async def switch_revision(conn, owner, expected, target, document=None):
    """Serialize releases and keep the former active revision as a backup."""
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('cognitive-core:weekly-report', 0))")
        active = await conn.fetchrow("SELECT sha256, owner_user_id FROM weekly_report_revisions WHERE active")
        if active and active["owner_user_id"] != owner:
            raise ValueError("the active report belongs to a different owner")
        previous = active["sha256"] if active else "empty"
        if previous != expected:
            raise ValueError(f"active revision changed, current SHA-256: {previous}")
        if document is not None:
            await conn.execute(
                """
                INSERT INTO weekly_report_revisions (owner_user_id, sha256, document)
                VALUES ($1, $2, $3) ON CONFLICT (owner_user_id, sha256) DO NOTHING
                """,
                owner, target, document,
            )
        if target != "empty":
            stored = await conn.fetchval(
                "SELECT document FROM weekly_report_revisions WHERE owner_user_id = $1 AND sha256 = $2",
                owner, target,
            )
            if stored is None:
                raise ValueError("requested backup does not exist")
            approved_report(stored, target)
        await conn.execute("UPDATE weekly_report_revisions SET active = false WHERE active")
        if target != "empty":
            await conn.execute(
                "UPDATE weekly_report_revisions SET active = true WHERE owner_user_id = $1 AND sha256 = $2",
                owner, target,
            )
        return {"sha256": target, "previous_sha256": previous}


async def run_on_server(mode, sha, expected, document):
    import asyncpg

    from app.config import settings

    conn = await asyncpg.connect(settings.database_url)
    try:
        owner = await private_owner(conn)
        if owner is None:
            raise ValueError("exactly one existing primary owner is required")
        if mode == "status":
            row = await active_revision(conn, owner)
            return {"sha256": row["sha256"] if row else "empty"}
        return await switch_revision(conn, owner, expected, sha, document)
    finally:
        await conn.close()


def hash_arg(value):
    if value != "empty" and not SHA256.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a lowercase SHA-256 or empty")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh", action="store_true", help="use the configured cogcore SSH host")
    parser.add_argument("mode", choices=("status", "check", "publish", "restore"))
    parser.add_argument("--file", type=Path, help="local UTF-8 HTML file, otherwise stdin")
    parser.add_argument("--sha256", type=hash_arg)
    parser.add_argument("--expect-current", type=hash_arg)
    args = parser.parse_args(argv)
    if args.mode != "status" and args.sha256 is None:
        parser.error("--sha256 is required")
    if args.mode in {"publish", "restore"} and args.expect_current is None:
        parser.error("--expect-current is required")
    try:
        document = None
        if args.mode in {"check", "publish"}:
            if args.file:
                with args.file.open("rb") as source:
                    document = source.read(MAX_BYTES + 1)
            else:
                document = sys.stdin.buffer.read(MAX_BYTES + 1)
            approved_report(document, args.sha256)
            if args.mode == "check":
                print(json.dumps({"sha256": args.sha256, "bytes": len(document), "verified": True}))
                return 0
        if args.ssh:
            remote = ["docker", "exec", "-i", "cognitive_api", "python",
                      "-m", "app.services.weekly_report", args.mode]
            if args.mode != "status":
                remote.extend(("--sha256", args.sha256, "--expect-current", args.expect_current))
            return subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "cogcore", shlex.join(remote)],
                input=document or b"", check=False,
            ).returncode
        print(json.dumps(asyncio.run(run_on_server(args.mode, args.sha256, args.expect_current, document))))
        return 0
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
