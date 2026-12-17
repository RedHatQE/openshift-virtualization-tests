<!-- Co-authored-by: Claude <noreply@anthropic.com> -->
# Manual Tests Reporter — JUnit XML generator

Interactive CLI that scans a tests directory for tests marked with
`@pytest.mark.manual`, shows each test's full context (docstrings, markers,
Polarion ID) one-by-one, prompts the tester for a pass/fail/skip verdict, and
writes a JUnit XML report. The report is uploaded to Datadog Test Visibility
via the **Jenkins manual tests upload job** — this tool does not upload
anything itself: there is no direct `datadog-ci` invocation, no
`DATADOG_API_KEY` requirement, no config file, and no batch mode.

## Usage

```bash
# Interactive run over the default tests directory (the repo's tests/)
uv run python -m scripts.manual_tests_reporter.manual_tests_reporter

# Scan a specific directory, with marker and keyword filters
uv run python -m scripts.manual_tests_reporter.manual_tests_reporter \
    --tests-dir tests/storage -m "gating" -k test_snapshot

# Keep the report at an explicit path (default: ./manual_tests_junit_<timestamp>.xml)
uv run python -m scripts.manual_tests_reporter.manual_tests_reporter \
    --tests-dir tests/virt -o /tmp/manual_virt.xml

# Custom suite name
uv run python -m scripts.manual_tests_reporter.manual_tests_reporter \
    --tests-dir tests/network --suite-name manual-network

# Auto-fill optional cluster suite tags from the connected cluster
uv run python -m scripts.manual_tests_reporter.manual_tests_reporter \
    --tests-dir tests/network --from-cluster

# Override individual suite tags
uv run python -m scripts.manual_tests_reporter.manual_tests_reporter \
    --tests-dir tests/network \
    --cnv-version 4.20.2 --ocp-version 4.20.5 \
    --cluster bm15a --storage-class ocs-storagecluster-ceph-rbd \
    --cni OVNKubernetes --ip-stack ipv4 --arch amd64

# Skip the job-name prompt with an explicit job_name tag
uv run python -m scripts.manual_tests_reporter.manual_tests_reporter \
    --tests-dir tests/virt --job-name manual-cnv-4.20-virt

# Dry run — print summary and target path, write nothing
uv run python -m scripts.manual_tests_reporter.manual_tests_reporter \
    --tests-dir tests/virt --dry-run
```

### Options

| Option | Description |
|---|---|
| `--tests-dir` | Tests directory to scan (default: the repo's `tests/`). |
| `-m`, `--marker` | Pytest marker expression (e.g. `gating`, `smoke and not tier3`); also emitted as the `marker` suite tag. |
| `-k`, `--keyword` | Keyword filter on test node IDs. |
| `-o`, `--output`, `--junit-output` | Destination JUnit XML file path (default: `./manual_tests_junit_<timestamp>.xml`). |
| `--suite-name` | `name` attribute of the `<testsuite>` element (default: `pytest`). |
| `--from-cluster` | Auto-fill the optional cluster suite tags (`cnv_version`, `cnv_xy_version`, `ocp_version`, `cluster`, `cluster_domain`, `cluster_id`, `storage_class`, `cni`, `ip_stack`, `arch`) from the connected cluster. Requires a kubeconfig; other modes work without one. |
| `--cnv-version` | Override the full `cnv_version` suite tag (e.g. `4.20.2`); also derives `cnv_xy_version` when `--cnv-xy-version` is not given. |
| `--cnv-xy-version` | Override the `cnv_xy_version` suite tag (e.g. `4.20`). |
| `--ocp-version` | Override the `ocp_version` suite tag (e.g. `4.20.5`). |
| `--job-name` | Explicit `job_name` suite tag; skips the pre-verdict job-name prompt. Must be non-empty. |
| `--cluster` | Override the `cluster` suite tag. |
| `--cluster-domain` | Override the `cluster_domain` suite tag. |
| `--cluster-id` | Override the `cluster_id` suite tag (cluster UUID). |
| `--storage-class`, `--sc` | Override the `storage_class` suite tag. |
| `--cni` | Override the `cni` suite tag. |
| `--ip-stack` | Override the `ip_stack` suite tag (`ipv4`, `ipv6`, `dual`). |
| `--arch` | Override the `arch` suite tag (e.g. `amd64`, `arm64`, `multi`). |
| `--dry-run` | Collect verdicts interactively and print the summary, suite metadata, and target output path without writing the XML file. |

### Interactive session

Before any verdict is collected, the CLI prompts once for the `job_name`
suite tag (unless `--job-name` was passed): press Enter to accept the
suggested default, or type a custom name. Aborting this prompt (Ctrl-C)
ends the run without writing a report.

The suggested default is auto-constructed as
`manual-cnv-<cnv_xy_version>-<scope>` — or `manual-<scope>` when no
`cnv_xy_version` tag is set — with an optional `-<arch>` suffix for
non-`amd64` architectures. `<scope>` is derived from the first 1–2 path
segments of `--tests-dir` below the last `tests/` component (e.g.
`tests/storage` → `storage`, `tests/virt/merge` → `virt-merge`). When no
path segments exist below the `tests/` component — i.e. `--tests-dir` is
the default `tests/` root itself or a directory not under `tests/` — the
`-m` marker expression is used (with `and`/`or`/`not` dropped), and
`pytest` is the final fallback.

Each test is then displayed with its full context, followed by the prompt
`Result (p=pass, f=fail, s=skip, q=quit)`. A failure asks for a defect
classification (Product Bug / Automation Bug / System Issue / To Investigate /
No Defect) and an optional comment.

Entering `q`, or interrupting with Ctrl-C, ends the session and **writes the
JUnit XML for the verdicts collected so far**. A run with no verdicts writes
nothing. If writing the JUnit report fails with an `OSError` (e.g. full disk
or unwritable path), the CLI prompts for an alternate output path (`~`
supported) so the collected verdicts are preserved; leaving the prompt blank
or pressing Ctrl-C aborts with exit code 1.

## JUnit XML schema

The generated file must stay Datadog-ingestible. Example:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
  <testsuite name="pytest" tests="2" failures="1" errors="0" skipped="0" time="0"
             timestamp="2025-01-15T12:34:56Z">
    <properties>
      <property name="dd_tags[cnv_xy_version]" value="4.20"/>
      <property name="dd_tags[cnv_version]" value="4.20.2"/>
      <property name="dd_tags[ocp_version]" value="4.20.5"/>
      <property name="dd_tags[job_name]" value="manual-cnv-4.20-storage"/>
      <property name="dd_tags[cluster]" value="bm15a-tlv2"/>
      <property name="dd_tags[cluster_domain]" value="tlv2.example.com"/>
      <property name="dd_tags[cluster_id]" value="9c75a4fe-1b58-4710-8537-3b7e2e0e0f63"/>
      <property name="dd_tags[storage_class]" value="ocs-storagecluster-ceph-rbd"/>
      <property name="dd_tags[cni]" value="OVNKubernetes"/>
      <property name="dd_tags[ip_stack]" value="dual"/>
      <property name="dd_tags[arch]" value="amd64"/>
      <property name="dd_tags[marker]" value="gating"/>
    </properties>
    <testcase classname="tests.storage.test_snapshot" name="test_snapshot_create"
              time="0" file="tests/storage/test_snapshot.py"/>
    <testcase classname="tests.storage.test_snapshot" name="test_snapshot_restore"
              time="0" file="tests/storage/test_snapshot.py">
      <properties>
        <property name="dd_tags[polarion_id]" value="CNV-1234"/>
        <property name="dd_tags[tfa.classification]" value="product_bug"/>
      </properties>
      <failure type="Product Bug" message="snapshot restore failed">Product Bug: snapshot restore failed</failure>
    </testcase>
  </testsuite>
</testsuites>
```

Schema details:

- `<testsuite name timestamp>` — `timestamp` is UTC ISO-8601
  (`YYYY-MM-DDTHH:MM:SSZ`). Suite-level counts (`tests`, `failures`,
  `skipped`, `errors`, `time`) reflect the collected verdicts; `time` is
  always `0` because durations are not tracked for manual verdicts.
- Optional suite-level `<properties>` with `dd_tags[...]` `<property>`
  elements: `job_name` is always set (prompted or `--job-name`); the rest
  (`cnv_xy_version`, `cnv_version`, `ocp_version`, `cluster`,
  `cluster_domain`, `cluster_id`, `storage_class`, `cni`, `ip_stack`,
  `arch`, `marker`) are filled from `--from-cluster`, the tag override
  flags, or `-m` / `--marker`. `cluster_id` comes from the cluster's
  `ClusterVersion.spec.clusterID`; `arch` prefers worker-labeled nodes and
  falls back to all nodes when no worker-labeled nodes exist (`multi` when
  heterogeneous). Datadog only ingests properties named
  `dd_tags[key]`; tag keys/values are sanitized to Datadog's allowed
  character set.
- `<testcase classname name time file>` — `classname`/`name` are split from
  the pytest node ID the same way pytest's own junitxml plugin does, so
  Datadog derives the same test identity; `time` is `0`; `file` is the
  repository-relative test file path.
- Optional per-test `dd_tags[polarion_id]` (when the test has a
  `@pytest.mark.polarion` ID) and, for failures, `dd_tags[tfa.classification]`
  mapped from the defect label (e.g. Product Bug → `product_bug`).
- `<failure type message>` for failed tests (`type` is the defect label,
  `message` the tester's comment) and `<skipped>` for skipped ones (with an
  optional `message` attribute when a comment is present).
- The UTF-8 encoded file must stay under **50 MiB** (the Datadog intake cap);
  writing at or above the cap fails before any file is produced.

The Jenkins upload job still supplies upload-side metadata such as
`uploaded_by`, `manual`, `team`, and `tier` on its end, so no suite-level
`team` or `tier` property is needed in the generated XML.

## Modules

| Module | Description |
|--------|-------------|
| `manual_tests_reporter.py` | CLI entry point: option handling, test display, interactive verdict collection, summary and report writing. |
| `collector.py` | AST-based discovery of `@pytest.mark.manual` tests (module `pytestmark`, class decorator, or test decorator) with full context: docstrings, markers, fixtures, Polarion IDs. |
| `cluster_info.py` | Auto-fill of the optional cluster suite tags from a connected OpenShift cluster; loaded lazily so cluster-less runs work without a kubeconfig. |
| `junit_report.py` | JUnit XML builder (`dd_tags[...]` properties, failure classification, sanitization) and atomic report writer with the 50 MiB size cap. |

## Running tests

```bash
uv run pytest scripts/manual_tests_reporter/tests -c scripts/manual_tests_reporter/tests/pytest.ini
```

Or via the tox entry point, as CI runs it:

```bash
uv run tox -e manual-tests-reporter-unittests
```
