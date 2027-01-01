# Workflow Window

Could a large pull request hide every file that would trigger your GitHub
Actions workflow? Check locally before pushing, even from a bare repository.
This is useful when a small code fix travels with thousands of generated
files and a required check might never start
([community report](https://github.com/orgs/community/discussions/57830)).

## Install and run

Download and extract the source ZIP from Releases. Use Python 3.9+, Git
2.45+ and a fresh virtual environment. From the extracted directory run

```sh
python -m pip install -r requirements.txt
python workflow_window.py -C /path/to/repo origin/main
python workflow_window.py -C /path/to/repo main topic --limit 300 --json
```

With uv in an active environment you can also use
`uv pip install -r requirements.txt`. Run `python -m unittest -q` to test.
Both refs must exist locally with enough history to find a unique merge
base. The second ref defaults to HEAD. Use a complete clone with current
refs. Uncommitted changes are ignored. No GitHub token is needed.

## Catch required checks that might stay pending

A docs-only PR can skip a required workflow even on a tiny diff.
[GitHub explains why the check can stay pending](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/skip-workflow-runs).
Identify the workflows responsible for your required checks, then specify
their exact repository-relative paths. Repeat the option for multiple files.

```sh
python workflow_window.py -C /path/to/repo main topic --require-pr .github/workflows/tests.yml
```

With `paths-ignore: ['docs/**']` and only `docs/guide.md` changed,
the listed workflow reports `no-match` and exits 1. Without this option,
zero matches alone are informational. Window risks still count for all
workflows. An absent file or missing `pull_request` trigger exits 2.
Use forward slashes and match letter case. This option is incompatible
with `--push`.

JSON adds a `required_pr` map keyed by workflow path. Values are
`no-match`, `risk`, `covered` or `unfiltered` (no PR path filter).
See `errors` for files that could not be evaluated. This checks only
the path condition. It cannot discover required job names, query
branch protection or guarantee that a check will report a result.

## Check workflows used by a merge queue

A green PR does not guarantee the same checks will start when queued.
[GitHub documents the separate merge_group trigger](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#merge_group).
For workflows expected to respond to that event, check their configuration
at the proposed tip before merging.

```sh
python workflow_window.py -C /path/to/repo main topic --require-queue .github/workflows/tests.yml
```

Repeat `--require-queue` for each expected file. You can also use
`--require-pr` for the same or different files. The usual PR diff scan still
runs. Push mode is separate. Read the QUEUE lines or JSON `required_queue` map.

* `missing` means no merge_group trigger. `excluded` means an explicit
  activity list omits checks_requested. Both cause exit 1.
* `present` means the trigger includes checks_requested explicitly or by
  default. `branch-review` means it also has branch filters. Check those
  against the queue target yourself. Neither status alone changes the exit code.
* A missing file or malformed activity list is an error (exit 2).

For a workflow intended for both events, one possible trigger is
`on: [pull_request, merge_group]`. Preserve any existing trigger settings
and review job conditions and permissions before changing a workflow.
This checks event declarations only. It cannot tell whether a queue is
enabled or whether a particular job will run successfully.

## Check a push to an existing branch

Before a fast-forward push, use the previous remote tip as the first ref
and the proposed tip as the second. Refresh the remote-tracking ref first.

```sh
python workflow_window.py -C /path/to/repo --push origin/main HEAD
```

This selects `on.push` filters at the new tip and compares the two endpoints.
Tag-only triggers are skipped. Confirm that any branch rules include your
branch. New branches, force pushes, tags and shallow clones are outside this
mode. The tool checks ancestry but cannot confirm that the supplied base
is the real remote tip.

Push JSON adds `event`, `commits` and `bypass`. Above 1,000 commits,
GitHub bypasses path filtering. The tool prints BYPASS and exits 0,
skipping the diff and workflow scan (`changed` is null and `filters` is empty).
Other trigger conditions still apply.

## Read the results

Suppose the PR adds one file under `app/` and 3,000 under `docs/`.
For a workflow containing this trigger

```yaml
on:
  pull_request:
    paths:
      - 'app/**'
```

the default report includes a line like

```text
RISK '.github/workflows/app.yml' paths matches=1 minimum-visible=0
```

The default window follows the [GitHub.com documentation](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#git-diff-comparisons)
at 3,000 files. Set `--limit` to match your installation.
For example, [Enterprise Server 3.21](https://docs.github.com/en/enterprise-server%403.21/actions/reference/workflows-and-actions/workflow-syntax#git-diff-comparisons)
documents 300.

For a window of W files and N nonmatching paths, at least W − N matches
must be visible, bounded between zero and the total number of matches.
The tool considers every possible ordering without guessing the server's order.

* **RISK** means there are matches, but enough other files to fill the window.
  Consider splitting the generated changes into a separate PR. For required
  checks, consider always starting the workflow and filtering inside jobs
  using the complete diff.
* **COVERED** means at least one match survives any ordering of the local diff.
* **NO MATCH** means the entire local diff has zero qualifying paths.
* **UNKNOWN** means that workflow could not be evaluated. Review it manually.

Exit 0 means no window risk, required path miss or queue trigger gap was found.
Exit 1 indicates at least one of these findings. Exit 2 takes priority for errors and unsupported
patterns. With `--json`, check `filters` and `errors` for partial results.
Fatal Git and usage errors go to stderr. Reports include commit IDs and
workflow filenames in JSON, but omit the individual changed paths.

## Scope

* Reads top-level `.yml` and `.yaml` files in `.github/workflows` at the PR
  tip and compares that tip to its merge base with the target branch.
  No checkout, workflow execution or API calls. Use trusted local Git
  configuration and review untrusted inputs before processing.
* Evaluates explicit lists of `paths` or `paths-ignore` under the selected event.
  Supports literal segments, case-sensitive `*` within a segment, whole
  `**` segments and ordered leading `!` exclusions for `paths`. Later matches
  override earlier ones. A trailing `/**` matches descendants.
  Patterns with character classes, escapes, braces, parentheses, `?`, `+`
  or embedded double stars are unsupported. Duplicate and merged YAML keys
  are rejected. Use valid workflow YAML and UTF-8 paths.
* Renames count as deletion plus addition. GitHub may detect renames,
  use a different diff or bypass filters after a timeout. Branch filters,
  activity types, job conditions, new branch pushes and workflow validity are
  outside scope. The result describes exposure to truncation only.
  Confirm actual runs on GitHub.

MIT licensed.
