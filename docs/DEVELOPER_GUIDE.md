# Project Structure

openshift-virtualization-tests is a public repository under the [RedHatQE organization](https://github.com/RedHatQE) on GitHub.

The project is structured as follows:
- [tests](../tests): Base directory for pytest tests
  - Each component has its own directory
  - Each feature has its own directory
- [utilities](../utilities): Base directory for utility functions
  - Each module contains a set of utility functions related to a specific topic, for example:
    - [infra](../utilities/infra.py): Infrastructure-related (cluster resources) utility functions
    - [constants](../utilities/constants/): Shared constants package — see [Code Organization](CODE_ORGANIZATION.md#constants-utilitiesconstants)
  - [tests/fixtures](../tests/fixtures/): Shared pytest fixture implementations — see [Code Organization](CODE_ORGANIZATION.md#fixtures-testsfixtures-and-conftestpy)
  - [unittests](../utilities/unittests): Mocked unit tests for utility modules, run with `uv run tox -e utilities-unittests`
- [libs](../libs): Shared domain libraries (`infra`, `net`, `storage`, `vm`)
- [scripts](../scripts): Standalone internal tooling and automation scripts (several include their own `tests/` suites)
- [docs](../docs): Documentation — including [Code Organization](CODE_ORGANIZATION.md) for constants, utilities, and fixtures
- [py_config](../tests/global_config.py) contains tests-specific configuration which can be controlled from the command line.
Please refer to [pytest-testconfig](https://github.com/wojole/pytest-testconfig) for more information.

This layout is also the map used to trace which tests a package update can affect — see [Dependency bumps](#dependency-bumps).


# Contribution
To contribute code to the project:

## Pull requests
- Fork the project and work on your forked repository
- Before submitting a new pull request:
  - Make sure you follow the [Coding and Style Guide](CODING_AND_STYLE_GUIDE.md)
  - Check the [prerequisites](#prerequisites) section under the [Development](#development) section
- PRs that are not ready for review (but needed to be pushed for any reason) should be set as `Draft` in GitHub.
  - When a PR is ready for review, mark it as ready for review.
- PRs should be relatively small; if needed, the PRs should be split and depend on each other.
  - Small PRs will get quicker review.
  - Small PRs comments will be fixed quicker and merged quicker.
  - Both the reviewer and the committer will benefit from this.
- When a refactor is needed as part of the current PR, the refactor should be done in another PR and the current PR should be rebased on it.
- Please address each comment in code review
  - If a comment is addressed and accepted:
      - The author should comment “done” and add 👍 if they agree with the resolution.
      - The author can then mark that comment as `resolved`.
  - If a comment was addressed and rejected or additional discussion is needed, add your input and do not resolve the comment.
  - To minimize the number of comments, please try to address all comments in one PR.
- The repository is using [CodeRabbit](https://www.coderabbit.ai/) for PR reviews; all comments must be addressed in the PR.
- Before a PR can be merged:
  - PRs must be verified and marked with "verified" label.
    - PRs must be reviewed and approved (by adding `/lgtm` comment or using GitHubs' approve) by at least two reviewers other than the committer.
      For the PR to be merged, the accepted reviewers are the ones that appear in the modified code's `OWNERS` file or root approvers.
    - PRs must be approved (by adding `/approve` comment) by at least one of the approvers in the root `OWNERS` file.
      If the `OWNERS` file relevant to the modified code contains `root-approvers: False`, the approvers in the root `OWNERS` file are not required to approve the PR.
  - All CI checks must pass.
    - If `can-be-merged` check is marked as failed, check the job to see the reason(s).

## Branching strategy
The project follows Red Hat Openshift Virtualization versions lifecycle.
If needed, once your PR is merged to `main`, cherry-pick your PR to the relevant branch(es).


# Development


## Prerequisites
  - Install [uv](https://docs.astral.sh/uv/)
  - Python 3.14 or a supported `uv` Python installation
  - Install the command-line tools used below as uv-managed tools:

```bash
uv tool install pre-commit
uv tool install tox
uv tool update-shell
```

Restart your shell, or source the startup file updated by `uv tool update-shell` (for example, `source ~/.bashrc`), so the tool executables are available in `PATH` to `uv run`.
The commands below intentionally invoke both tools through `uv run`.

## Coding standards and style guide
- Refer to the [coding_and_style guide](CODING_AND_STYLE_GUIDE.md) for style guide rules.

## Interacting with Kubernetes/OpenShift APIs
The project utilizes [openshift-python-wrapper](https://github.com/RedHatQE/openshift-python-wrapper).
Please refer to the [documentation](https://github.com/RedHatQE/openshift-python-wrapper/blob/main/README.md)
and the [examples](https://github.com/RedHatQE/openshift-python-wrapper/tree/main/examples) for more information.

## How to verify your patch

Determining the depth of verification steps for each patch is left for the
author and their reviewer. It's required that the procedure used to verify a
patch is listed in comments to the review request.

### Check the code

We use the checks defined in `.pre-commit-config.yaml`. Install the Git hooks with:

```bash
uv run pre-commit install
```

Run all pre-commit checks with:

```bash
uv run pre-commit run --all-files
```

The configuration includes autoflake, Ruff, Flake8, mypy, gitleaks, TOML validation,
large-file detection, and the project policy hooks: the stateless
`check-banned-paths`/`check-banned-constructs` whole-file hooks and the staged-diff
`check_policy.py` families (staged paths, forbidden pytest skips, mechanical Python
rules, explicit resource clients, reviewed linter-directive exceptions, new
product-test STD structure, and STP link verification).

`AGENTS.md` is authoritative for contribution policy. See the
[`scripts/pre_commit_hooks/README.md`](../scripts/pre_commit_hooks/README.md) for the
hooks' exact scope, staged/index ratchet behavior, and the CI enforcement tiers
(pre-commit.ci for the stateless hooks, the Pre-commit Policy Checks GitHub Actions
workflow for the staged-diff tier). In particular, even `uv run pre-commit run --all-files` checks the staged/index policy snapshot rather
than auditing every historical worktree violation.

Some hooks automatically fix files. If a hook changes a file, stage the fix and run the
checks again. Commit messages are checked by gitlint (<https://jorisroovers.com/gitlint/>).


### tox
CI uses [tox](https://tox.readthedocs.io/en/latest/) and will run the code under tox.ini
To check for issues locally run:

```bash
uv run tox
```

### Commit message

It is essential to have a good commit message if you want your change to be reviewed.

- Write a short one-line summary
- Use the present tense (fix instead of fixed)
- Use the past tense when describing the status before this commit
- Add a link to the related jira card (required for any significant automation work)
  - `jira-ticket: https://issues.redhat.com/browse/<jira_id>`
  - The card will be automatically closed once PR is merged

### Request a test execution plan

Comment on your GitHub PR:

```bash
/test-plan
```

This triggers CodeRabbit to analyze the PR's changed files and post an inline review comment with a test execution plan (smoke/gating impact, affected tests to run). CodeRabbit also posts this test execution plan automatically once a non-bot PR is marked with the `verified` label.

### CodeRabbit post-merge learnings

After a pull request merges into the default branch, CodeRabbit can open a follow-up pull request that documents new CodeRabbit "Learnings added" guidance into [`AGENTS.md`](../AGENTS.md). Only the `Learning:` text is documented (not learning metadata). General / repository-wide rules go in the root `AGENTS.md`. Learnings that are specifically about a directory or area go in a nested `AGENTS.md` in that area (created if needed); `File:` is used as a hint for which directory when present. The action does not update `.coderabbit.yaml` for learnings.

**Trigger**

- Configured in `.coderabbit.yaml` under `reviews.post_merge_actions` as `CodeRabbit learnings from merged PR`.
- Runs only when that action's checkbox is still checked in the CodeRabbit walkthrough at merge time.

**Where it looks for learnings**

CodeRabbit-authored comments that contain a "Learnings added" marker (a Markdown heading, or an HTML `<summary>…Learnings added…</summary>` details block), in any of:

- top-level conversation comments
- inline review comments (Files changed), including replies in those threads
- pull request review bodies

**Acknowledgment (when a learning is skipped)**

- Inline review threads: skip the learning only if a human (not a bot) posted a direct reply **after** that "Learnings added" comment in the **same** review thread.
- Top-level conversation comments and review bodies: a later unrelated human comment in the PR conversation does **not** count as acknowledgment; those learnings are still documented.

**When it does nothing (no-op)**

No follow-up pull request is opened when there are no qualifying "Learnings added" markers, every remaining learning is already documented in the applicable root or nested `AGENTS.md`, or all remaining inline learnings were acknowledged in the same thread. The post-merge result comment reports that no update was needed.

If comments cannot be read at all, the post-merge result reports an incomplete scan.

**Follow-up pull request**

When there is work to do, CodeRabbit opens one follow-up pull request against the default branch with the documented rules. The follow-up title and description are set by the CodeRabbit platform (not fully customizable via the action prompt). To find which merged pull request triggered a follow-up:

- On the **source** merged pull request, open the 🚀 Post-Merge Actions result comment (it links to the follow-up).
- On the **follow-up** pull request, check the timeline for a cross-reference to the source pull request.

**Failure**

If creating the follow-up pull request fails, CodeRabbit reports the failure in the post-merge result comment on the merged pull request.

### Re-run smoke tests

Comment on your GitHub PR (OWNER / MEMBER / COLLABORATOR only):

```bash
/rerun-smoke
```

This adds the `retest-smoke` label so Jenkins job `github-events-listener` can pick up a smoke re-run (Jenkins typically removes the label after processing).
If `retest-smoke` is already on the PR and was added less than 4 hours ago, the workflow skips re-adding the label and logs guidance to check that Jenkins job.
If the label is still present and older than 4 hours, the workflow removes and re-adds it so Jenkins sees a fresh labeled event.
A thumbs-up on the comment means the workflow accepted the request and added or refreshed the label.
If the request is skipped (4-hour cooldown, or label present without usable label history), the thumbs-up is replaced with 👎 — check the workflow Action logs and Jenkins job `github-events-listener`.

### Dependency bumps

- **Automated security updates on release branches**: Daily at 06:00 UTC (and `workflow_dispatch`), `.github/workflows/cve-patcher.yml` with `.github/renovate-cve.json` runs self-hosted Renovate on `main`, `cnv-5.0`, `cnv-4.23`, and `cnv-4.22`. `scripts/cve_patcher/filter_osv_db.py` pre-filters the `renovatebot/osv-offline` PyPI database to High/Critical CVEs (CVSS >= 7.0), and Renovate (`renovatebot/github-action`) opens/updates `pyproject.toml` and `uv.lock` security PRs (bumping direct dependencies via `uv add --no-sync` and constraining transitive dependencies under `[tool.uv] constraint-dependencies` via `scripts/cve_patcher/update_pyproject_cve.py`, consistent with the manual convention below) with the `security-cve` label (exempt from `close-stale-prs.yml`) and tracks unresolved High/Critical CVEs in the `CVE Dependency Dashboard` issue. Routine weekly bumps and `lockFileMaintenance` stay on `main` via `renovate.json` (with `vulnerabilityAlerts` disabled to avoid overlap). Container base-image CVEs are not covered. Update `baseBranchPatterns` in `.github/renovate-cve.json` when release branches are added or retired. Additionally, `scripts/cve_patcher/report_wrapper_cves.py` maintains a rolling `High/Critical CVEs via openshift-python-wrapper` issue (label `security-cve`) for CVEs originating from `openshift-python-wrapper` or dependencies pulled exclusively by it.
- **Update `pyproject.toml` and `uv.lock`**:
  - **Direct dependency (bump minimum version):** run `uv add '<package>>=<version>'` to update `pyproject.toml` and `uv.lock` together (add `--upgrade-package <package>` to also pull the latest release if `uv.lock` already satisfies `>=<version>`; use `--optional <extra>` or `--group <group>` for optional/dev dependencies, and `--marker "<marker>"` to preserve platform markers).
  - **Transitive-only dependency (minimum version without adding a direct dependency):** add a constraint under `[tool.uv]` `constraint-dependencies` in `pyproject.toml` (for example `constraint-dependencies = ["<package>>=<version>"]`), then run `uv lock --upgrade-package <package>`.
  - **Lockfile-only refresh (no `pyproject.toml` change):** run `uv lock --upgrade-package <package>` (or `uv lock --upgrade` for all packages; see [Getting started](GETTING_STARTED.md#installation)).
  - Verify lockfile consistency with `uv lock --check` and sync your environment with `uv sync --locked`.
- **Check the upstream package repository for breaking changes**:
  - Review the package's release notes, changelog, or diff between the previous locked version and the new version in its upstream repository for breaking changes, deprecations, or removed APIs.
- **Use [Project Structure](#project-structure) to pick manual tests** (in addition to the standard checks in this guide):
  - Find direct imports with `git grep -n "<module_name>" -- conftest.py tests utilities libs scripts` (note the Python import name can differ from the package name, e.g. `openshift-python-wrapper` → `ocp_resources`).
  - For transitive dependencies, trace which direct dependency pulls them in with `uv tree --invert --package <package_name>`.
  - Scope manual test runs to what is affected:
    - **Core / cross-cutting dependencies** (`conftest.py`, shared `utilities/`, `libs/`, API/HTTP clients, or pytest plugins): run `uv run pytest -m smoke` (and representative tests in affected `tests/<component>/` directories for major or high-impact bumps).
    - **Domain-specific dependencies** (used only by specific components or utilities): run the matching `tests/<component>/<feature>/` tests, plus `utilities/unittests/` (`uv run tox -e utilities-unittests`) or the matching `tests/` suite under `scripts/` (isolated from the root `conftest.py` via `--confcutdir=<tests_dir>` and either `-c <tests_dir>/pytest.ini` or `-o addopts=""`).
  - See [Running Tests](RUNNING_TESTS.md) for CLI filtering options (`-m`, `-k`, `--tc-file`).

### Run the tests via a Jenkins job

#### Build and push a container with your changes

Comment on your GitHub PR:

```bash
/build-and-push-container
```

You can add additional arguments when creating the container. Supported arguments can be found in the Dockerfile
and Makefile of the openshift-virtualization-tests repository.

For example, this command will create a container with the openshift-virtualization-tests PR it was run against and a specific commit of
a wrapper PR:

```bash
/build-and-push-container --build-arg OPENSHIFT_PYTHON_WRAPPER_COMMIT=<commit_hash>
```

Container created with the `/build-and-push-container` command is automatically pushed to quay and can be used by
Jenkins test jobs for verification (see `Run the Jenkins test jobs for openshift-virtualization-tests` section for more details).

#### Run the Jenkins test jobs for openshift-virtualization-tests

Open relevant test jobs in jenkins
Click on Build with Parameters.
Under `CLUSTER_NAME` enter your cluster's name.
Under `IMAGE_TAG` enter your image tag, example: openshift-virtualization-tests-github:pr-<pr_number>
This same field can be used to test a specific container created from an openshift-virtualization-tests PR.

To pass parameters to pytest command add them to `PYTEST_PARAMS`.
for example `-k 'network'` will run only tests that match 'network' keyword
