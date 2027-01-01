"""Check whether a pull request or push path filter could miss all matches."""
import argparse
from fnmatch import fnmatchcase
import json
import os
import subprocess
import sys

import yaml


class WorkflowLoader(yaml.BaseLoader):
    """Preserve scalars such as 'on'. Reject ambiguous mappings."""

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        if len(mapping) != len(node.value) or "<<" in mapping:
            raise ValueError("duplicate or merged YAML keys")
        return mapping


def load_triggers(raw):
    try:
        doc = yaml.load(raw.decode("utf-8-sig"), Loader=WorkflowLoader)
    except (UnicodeError, yaml.YAMLError, RecursionError) as exc:
        raise ValueError("cannot parse workflow YAML") from exc
    if not isinstance(doc, dict) or "on" not in doc:
        raise ValueError("missing workflow triggers")
    return doc["on"]


def queue_status(triggers):
    if isinstance(triggers, str):
        return "present" if triggers == "merge_group" else "missing"
    if isinstance(triggers, list):
        return "present" if "merge_group" in triggers else "missing"
    if not isinstance(triggers, dict):
        raise ValueError("invalid workflow triggers")
    if "merge_group" not in triggers:
        return "missing"
    event = triggers["merge_group"]
    if event in ("", "null", "~"):
        return "present"
    if not isinstance(event, dict):
        raise ValueError("invalid merge_group trigger")
    if "types" in event:
        kinds = event["types"]
        if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
            raise ValueError("expected merge_group activity list")
        if "checks_requested" not in kinds:
            return "excluded"
    if "branches" in event or "branches-ignore" in event:
        return "branch-review"
    return "present"


def read_filter(raw, *, push=False, required=False):
    return path_filter(load_triggers(raw), push=push, required=required)


def path_filter(triggers, *, push=False, required=False):
    if required:
        if isinstance(triggers, str):
            present = triggers == "pull_request"
        elif isinstance(triggers, (dict, list)):
            present = "pull_request" in triggers
        else:
            present = False
        if not present:
            raise ValueError("required workflow has no pull_request trigger")
    if not isinstance(triggers, dict):
        return None
    trigger = "push" if push else "pull_request"
    event = triggers.get(trigger)
    if event in (None, "", "null", "~"):
        return None
    if not isinstance(event, dict):
        raise ValueError(f"invalid {trigger} trigger")
    if push and ("tags" in event or "tags-ignore" in event):
        if "branches" not in event and "branches-ignore" not in event:
            return None
    keys = [k for k in ("paths", "paths-ignore") if k in event]
    if not keys:
        return None
    if len(keys) > 1:
        raise ValueError("conflicting path filters")
    key = keys[0]
    values = event[key]
    if not isinstance(values, list) or not values:
        raise ValueError("expected a nonempty list of patterns")
    rules = []
    for item in values:
        if not isinstance(item, str):
            raise ValueError("expected string patterns")
        negative = item.startswith("!")
        if negative and key == "paths-ignore":
            raise ValueError("negation in paths-ignore")
        parts = item[int(negative):].split("/")
        if any(not p or p in (".", "..") or ("**" in p and p != "**")
               or any(c in p for c in "!?[]+\\{}()\r\n") for p in parts):
            raise ValueError("unsupported path pattern")
        rules.append((not negative, parts))
    if not any(include for include, _ in rules):
        raise ValueError("missing positive pattern")
    return key, rules


def matches(parts, path):
    # Track reachable segment offsets. A globstar can consume any suffix
    # of the remaining segments before the next pattern component.
    reachable = {0}
    for index, part in enumerate(parts):
        if not reachable:
            return False
        if part == "**":
            start = min(reachable) + int(index == len(parts) - 1)
            reachable = range(start, len(path) + 1)
        else:
            reachable = {i + 1 for i in reachable
                         if i < len(path) and fnmatchcase(path[i], part)}
    return len(path) in reachable


def assess(spec, paths, limit):
    key, rules = spec
    count = 0
    for path in paths:
        parts = path.split("/")
        included = False
        for positive, pattern in reversed(rules):
            if matches(pattern, parts):
                included = positive
                break
        count += included != (key == "paths-ignore")
    other = len(paths) - count
    risk = count > 0 and other >= limit
    return dict(filter=key, matching=count, nonmatching=other, risk=risk,
                minimum_visible=max(0, count - max(0, len(paths) - limit)))


def scan(repo, base, head, limit, *, push=False, required=(), queue=()):
    if queue and push:
        raise ValueError("--require-queue cannot be used with --push")
    if required and push:
        raise ValueError("--require-pr cannot be used with --push")
    pending = set(required) | set(queue)

    def git(*args):
        proc = subprocess.run(["git", "-C", repo, *args], capture_output=True,
                              env=dict(os.environ, GIT_NO_LAZY_FETCH="1",
                                       GIT_TERMINAL_PROMPT="0"))
        if proc.returncode:
            raise ValueError(f"git {args[0]} failed, check refs and local history")
        return proc.stdout

    def commit(ref):
        return git("rev-parse", "--verify", "--end-of-options",
                   ref + "^{commit}").strip().decode("ascii")

    base, head = commit(base), commit(head)
    if push and git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("push check requires a complete history")
    bases = git("merge-base", "--all", base, head).splitlines()
    if len(bases) != 1:
        raise ValueError("expected one merge base")
    start = bases[0].decode("ascii")
    extra = {}
    if queue:
        extra["required_queue"] = {}
    if required:
        extra["required_pr"] = {}
    if push:
        if start != base:
            raise ValueError("push check requires a fast-forward from the previous branch tip")
        commits = int(git("rev-list", "--count", base + ".." + head, "--"))
        extra = dict(event="push", commits=commits, bypass=commits > 1000)
        if extra["bypass"]:
            return dict(merge_base=start, head=head, changed=None, limit=limit,
                        filters=[], errors=[], **extra)
    raw = git("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
              "--no-relative", "--name-only", "-z", start, head, "--")
    paths = raw.decode("utf8").split("\0")[:-1]
    rows = []
    errors = []
    tree = git("ls-tree", "--full-tree", "-z", head, "--", ".github/workflows/")
    for entry in tree.split(b"\0")[:-1]:
        meta, name = entry.split(b"\t", 1)
        if not name.endswith((b".yaml", b".yml")):
            continue
        file = name.decode("utf8")
        watched = file in required
        pending.discard(file)
        mode, _, oid = meta.split()
        try:
            if mode not in (b"100644", b"100755"):
                raise ValueError("expected regular workflow file")
            triggers = load_triggers(git("cat-file", "blob", oid.decode("ascii")))
            if file in queue:
                extra["required_queue"][file] = queue_status(triggers)
            spec = path_filter(triggers, push=push, required=watched)
            status = "unfiltered"
            if spec:
                row = dict(workflow=file, **assess(spec, paths, limit))
                rows.append(row)
                if not row["matching"]:
                    status = "no-match"
                else:
                    status = "risk" if row["risk"] else "covered"
            if watched:
                extra["required_pr"][file] = status
        except ValueError as exc:
            errors.append(dict(workflow=file, error=str(exc)))
    for file in sorted(pending):
        errors.append(dict(workflow=file, error="required workflow missing at head"))
    return dict(merge_base=start, head=head, changed=len(paths), limit=limit,
                filters=rows, errors=errors, **extra)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", help="PR target ref or previous branch tip for --push")
    parser.add_argument("head", nargs="?", default="HEAD", help="new tip (default HEAD)")
    parser.add_argument("-C", default=".", metavar="REPO", help="repository root")
    parser.add_argument("--limit", type=int, default=3000, help="file window (default 3000)")
    parser.add_argument("--push", action="store_true",
                        help="check a fast-forward push to an existing branch")
    parser.add_argument("--require-pr", action="append", default=[], metavar="FILE",
                        help="also fail on zero PR matches for this workflow path (repeatable)")
    parser.add_argument("--require-queue", action="append", default=[], metavar="FILE",
                        help="check this workflow for merge_group checks_requested (repeatable)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("limit must be positive")
    try:
        report = scan(args.C, args.base, args.head, args.limit, push=args.push,
                      required=args.require_pr, queue=args.require_queue)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"Cannot inspect diff: {exc}\n")
    if args.json:
        print(json.dumps(report, indent=2))
    elif report.get("bypass"):
        print(f"BYPASS push of {report['commits']} commits exceeds the 1000-commit threshold")
    else:
        event = "push" if args.push else "PR"
        print(f"{report['changed']} changed paths, window {args.limit}, "
              f"{len(report['filters'])} {event} filters")
        for row in report["filters"]:
            label = "RISK" if row["risk"] else ("COVERED" if row["matching"] else "NO MATCH")
            print(label, ascii(row["workflow"]), row["filter"],
                  f"matches={row['matching']} minimum-visible={row['minimum_visible']}")
        for file, status in report.get("required_pr", {}).items():
            print("REQUIRED", ascii(file), status)
        for file, status in report.get("required_queue", {}).items():
            print("QUEUE", ascii(file), status)
        for row in report["errors"]:
            print("UNKNOWN", ascii(row["workflow"]), row["error"])
    if report["errors"]:
        return 2
    missed = "no-match" in report.get("required_pr", {}).values()
    queue_gap = any(value in ("missing", "excluded")
                    for value in report.get("required_queue", {}).values())
    return int(missed or queue_gap or any(row["risk"] for row in report["filters"]))


if __name__ == "__main__":
    sys.exit(main())
