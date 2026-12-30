#!/usr/bin/env python3
"""Create GitHub issues from docs/security-audit-tickets.md.

A one-off, safe to delete once the issues exist. Run it from anywhere; paths
resolve against the repository root.

    python3 scripts/create-security-issues.py --dry-run     # see what it would do
    python3 scripts/create-security-issues.py               # create them

**The markdown file is the source of truth, not this script.** Bodies are
parsed out of it rather than duplicated here, so editing a ticket means
editing the doc — there is no second copy to drift. That also makes a re-run
after an edit meaningful rather than dangerous.

Idempotent: existing issues are matched by title and skipped, so a re-run after
a partial failure creates only what is missing. It never edits or closes an
issue it did not create in this run — reconciling an edited doc with an issue
somebody has since commented on is a judgement call, not a script's job.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DOC = REPO_ROOT / "docs" / "security-audit-tickets.md"
DEFAULT_REPO = "sokmesakhiev/rally"

# Every ticket gets `security`. The second label comes from its Priority line,
# and audit-prep tickets get a third so the findings can be filtered on their
# own — those are the ones that represent live risk.
SEVERITY_LABELS = {
    "critical": ("severity:critical", "B60205"),
    "high": ("severity:high", "D93F0B"),
    "medium": ("severity:medium", "FBCA04"),
    "low": ("severity:low", "0E8A16"),
    "blocking": ("severity:high", "D93F0B"),
}
BASE_LABELS = {
    "security": ("security", "5319E7"),
    "audit-prep": ("audit-prep", "1D76DB"),
}


def run(args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, check=check)


def require_gh() -> None:
    try:
        run(["gh", "auth", "status"])
    except FileNotFoundError:
        sys.exit("gh is not installed or not on PATH.")
    except subprocess.CalledProcessError as exc:
        sys.exit(f"gh is not authenticated:\n{exc.stderr.strip()}")


def parse_tickets(doc: Path) -> list[dict]:
    """Split the doc on `## ` headings.

    Headings under `# Audit preparation` are flagged so they can be labelled
    differently; the preamble before the first `## ` is skipped, and so is the
    `# Audit preparation` divider itself.
    """
    text = doc.read_text(encoding="utf-8")
    tickets: list[dict] = []
    current: dict | None = None
    in_prep = False

    for line in text.splitlines():
        if line.startswith("# ") and not line.startswith("## "):
            # A top-level heading ends whatever ticket was open and may switch
            # us into the audit-preparation half of the document.
            if current:
                tickets.append(current)
                current = None
            in_prep = "audit preparation" in line.lower()
            continue

        if line.startswith("## "):
            if current:
                tickets.append(current)
            current = {"title": line[3:].strip(), "body": [], "prep": in_prep}
            continue

        if current is not None:
            current["body"].append(line)

    if current:
        tickets.append(current)

    for ticket in tickets:
        body = "\n".join(ticket["body"]).strip()
        ticket["body"] = body
        ticket["severity"] = severity_of(body)
    return tickets


def severity_of(body: str) -> str:
    match = re.search(r"^\*\*Priority:\*\*\s*(\w+)", body, re.MULTILINE)
    if not match:
        return "medium"
    word = match.group(1).lower()
    return word if word in SEVERITY_LABELS else "medium"


def ensure_labels(repo: str, tickets: list[dict], dry_run: bool) -> None:
    wanted = dict(BASE_LABELS)
    for ticket in tickets:
        name, colour = SEVERITY_LABELS[ticket["severity"]]
        wanted[name] = (name, colour)

    for name, colour in wanted.values():
        if dry_run:
            print(f"  would ensure label {name}")
            continue
        # `--force` updates the colour if the label already exists, which keeps
        # a re-run from failing on a label somebody created by hand.
        run(["gh", "label", "create", name, "--repo", repo,
             "--color", colour, "--force"], check=False)


def existing_titles(repo: str) -> set[str]:
    result = run([
        "gh", "issue", "list", "--repo", repo, "--state", "all",
        "--limit", "500", "--json", "title",
    ])
    return {row["title"] for row in json.loads(result.stdout or "[]")}


def ensure_milestone(repo: str, title: str, dry_run: bool) -> bool:
    """Returns whether the milestone can be used.

    `gh issue create --milestone` fails the whole call on an unknown
    milestone, so a missing one has to be created first — and if that fails
    (it needs push access), carrying on without it beats creating no issues.
    """
    if dry_run:
        print(f"  would ensure milestone {title!r}")
        return True

    listed = run(["gh", "api", f"repos/{repo}/milestones", "--jq", ".[].title"],
                 check=False)
    if title in (listed.stdout or "").splitlines():
        return True

    created = run(["gh", "api", f"repos/{repo}/milestones",
                   "-f", f"title={title}"], check=False)
    if created.returncode != 0:
        print(f"  ! could not create milestone {title!r}, continuing without it")
        return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--doc", type=Path, default=DEFAULT_DOC)
    parser.add_argument("--milestone", default="Security audit",
                        help="empty string to skip milestones entirely")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not args.doc.exists():
        sys.exit(f"not found: {args.doc}")
    if not args.dry_run:
        require_gh()

    tickets = parse_tickets(args.doc)
    if not tickets:
        sys.exit(f"no `## ` headings found in {args.doc}")

    print(f"{len(tickets)} tickets parsed from {args.doc.name}\n")

    ensure_labels(args.repo, tickets, args.dry_run)
    use_milestone = bool(args.milestone) and ensure_milestone(
        args.repo, args.milestone, args.dry_run)

    seen = set() if args.dry_run else existing_titles(args.repo)
    created = skipped = 0

    for ticket in tickets:
        title = ticket["title"]
        if title in seen:
            print(f"  = skip (exists)  {title}")
            skipped += 1
            continue

        labels = ["security", SEVERITY_LABELS[ticket["severity"]][0]]
        if ticket["prep"]:
            labels.append("audit-prep")

        # A pointer back to the doc, because an issue body is a snapshot and
        # the file is the thing that gets updated.
        body = (f"{ticket['body']}\n\n---\n\nFrom "
                f"`docs/security-audit-tickets.md`; see "
                f"`docs/security-audit-readiness.md` for the full review.")

        if args.dry_run:
            print(f"  + create        {title}")
            print(f"        labels: {', '.join(labels)}   body: {len(body)} chars")
            created += 1
            continue

        cmd = ["gh", "issue", "create", "--repo", args.repo,
               "--title", title, "--body", body]
        for label in labels:
            cmd += ["--label", label]
        if use_milestone:
            cmd += ["--milestone", args.milestone]

        result = run(cmd, check=False)
        if result.returncode != 0:
            print(f"  ! failed        {title}\n    {result.stderr.strip()}")
            continue

        print(f"  + {result.stdout.strip()}  {title}")
        created += 1

    verb = "would create" if args.dry_run else "created"
    print(f"\n{verb} {created}, skipped {skipped}")


if __name__ == "__main__":
    main()
