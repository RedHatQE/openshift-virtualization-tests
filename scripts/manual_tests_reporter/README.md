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
    --cnv-version 4.20.2 --ocp-version 4.20.5 --cnv-channel stable \
    --hco-bundle-version v4.20.2.rhel9-72 \
    --cluster bm15a --storage-class ocs-storagecluster-ceph-rbd \
    --cni OVNKubernetes --ip-stack ipv4 --arch amd64

# Skip the job-name prompt with an explicit job_name tag
uv run python -m scripts.manual_tests_reporter.manual_tests_reporter \
    --tests-dir tests/virt --job-name manual-cnv-4.20-virt

# Optional display name and suite-level team/tier tags (omitted unless passed)
uv run python -m scripts.manual_tests_reporter.manual_tests_reporter \
    --tests-dir tests/network --job-name manual-cnv-4.20-network \
    --job-display-name "manual CNV 4.20 network" \
    --team "CNV Network" --tier 2

# Dry run — print summary and target path, write nothing
uv run python -m scripts.manual_tests_reporter.manual_tests_reporter \
    --tests-dir tests/virt --dry-run
```

### Options

| Option | Description |
|---|---|
| `--tests-dir` | Tests directory to scan (default: the repo's `tests/`). |
| `-m`, `--marker` | Pytest marker expression matched against explicit `@pytest.mark.*` / `pytestmark` decorators only (e.g. `gating`, `smoke and not tier3`). Inferred team, `tier2`, and `arch` markers are added only when emitting per-testcase JUnit XML properties, not during `-m` selection. The value is also emitted as the `marker` suite tag (spaces preserved). |
| `-k`, `--keyword` | Keyword filter on test node IDs. |
| `-o`, `--output`, `--junit-output` | Destination JUnit XML file path (default: `./manual_tests_junit_<timestamp>.xml`). |
| `--suite-name` | `name` attribute of the `<testsuite>` element (default: `pytest`). |
| `--from-cluster` | Auto-fill the 13 cluster-derived suite tags listed below from the connected cluster. Requires a kubeconfig; other modes work without one. |
| `--cnv-version` | Override the full `cnv_version` suite tag (e.g. `4.20.2`); also derives `cnv_xy_version` when `--cnv-xy-version` is not given. |
| `--cnv-xy-version` | Override the `cnv_xy_version` suite tag (e.g. `4.20`). |
| `--hco-bundle-version` | Override the `hco_bundle_version` suite tag (e.g. `v5.1.0.rhel9-72`); also derives `cnv_xy_version` when it is not set otherwise. With `--from-cluster`, passing this flag skips the cluster-side InstallPlan/`machine-config-daemon` pod-exec lookup for this tag. |
| `--ocp-version` | Override the `ocp_version` suite tag (e.g. `4.20.5`). |
| `--cnv-channel` | Override the `cnv_channel` suite tag (e.g. `stable`, `candidate`, `nightly`). |
| `--iib-image` | Override the `iib_image` suite tag (the IIB catalog image). |
| `--job-name` | Explicit `job_name` suite tag; skips the pre-verdict job-name prompt. Must be non-empty. |
| `--job-display-name` | Optional `job_display_name` suite tag; defaults to `job_name` when omitted. Internal spaces are preserved. |
| `--cluster` | Override the `cluster` suite tag. |
| `--cluster-domain` | Override the `cluster_domain` suite tag. |
| `--cluster-id` | Override the `cluster_id` suite tag. |
| `--storage-class`, `--sc` | Override the `storage_class` suite tag. |
| `--cni` | Override the `cni` suite tag. |
| `--ip-stack` | Override the `ip_stack` suite tag (`ipv4`, `ipv6`, `dual`). |
| `--arch` | Override the `arch` suite tag (e.g. `amd64`, `arm64`, `multi`). |
| `--team` | Optional suite-level `team` tag (e.g. `CNV Network`); omitted from the XML unless explicitly passed. |
| `--tier` | Optional suite-level `tier` tag (e.g. `2`); omitted from the XML unless explicitly passed. |
| `--dry-run` | Collect verdicts interactively and print the summary, suite metadata, and target output path without writing the XML file. |

Explicit CLI override flags always win over `--from-cluster` values.

### Cluster-derived tags (`--from-cluster`)

`--from-cluster` fills these 13 suite tags from the connected OpenShift
cluster; each query fails soft, so tags it cannot determine are simply
omitted:

- `cnv_version` — from the HyperConverged CR status; `cnv_xy_version` is
  derived from it.
- `hco_bundle_version` — the HCO bundle image located via the CNV
  `Subscription`'s installed CSV and the matching `InstallPlan` bundle
  lookup, inspected with `skopeo` inside a running `machine-config-daemon`
  pod (joined `<version>-<release>` image labels, e.g. `v5.1.0.rhel9-72`).
- `ocp_version` — from `ClusterVersion` status.
- `cnv_channel` — the `kubevirt-hyperconverged` `Subscription` channel.
- `iib_image` — the `CatalogSource` image, set only when CNV was installed
  from an IIB (image reference containing `/iib:` or `/iib@`).
- `cluster` — the cluster's `infrastructureName`.
- `cluster_id` — also `infrastructureName`, i.e. the same value as `cluster`.
- `cluster_domain` — the base domain parsed from the API server URL,
  without the `api.` prefix or the cluster-name label (e.g.
  `https://api.rnetser-test.itup.cnv-qe.rhood.us:6443` →
  `itup.cnv-qe.rhood.us`).
- `storage_class` — the default storage class.
- `cni` — the cluster network type (e.g. `OVNKubernetes`).
- `ip_stack` — `ipv4`, `ipv6`, or `dual`, derived from the cluster network
  CIDRs.
- `arch` — node `kubernetes.io/arch` labels, preferring worker-labeled
  nodes and falling back to all nodes when none are worker-labeled (`multi`
  when heterogeneous).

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
  <testsuite name="pytest" tests="2" failures="1" errors="0" skipped="0" time="173.4"
             timestamp="2025-01-15T12:34:56Z">
    <properties>
      <property name="dd_tags[cnv_xy_version]" value="4.20"/>
      <property name="dd_tags[cnv_version]" value="4.20.2"/>
      <property name="dd_tags[hco_bundle_version]" value="v4.20.2.rhel9-72"/>
      <property name="dd_tags[ocp_version]" value="4.20.5"/>
      <property name="dd_tags[cnv_channel]" value="stable"/>
      <property name="dd_tags[iib_image]" value="registry.example.com/iib:447600-cnv-4.20"/>
      <property name="dd_tags[job_name]" value="manual-cnv-4.20-network"/>
      <property name="dd_tags[job_display_name]" value="manual CNV 4.20 network"/>
      <property name="dd_tags[cluster]" value="bm15a-tlv2"/>
      <property name="dd_tags[cluster_domain]" value="tlv2.example.com"/>
      <property name="dd_tags[cluster_id]" value="bm15a-tlv2"/>
      <property name="dd_tags[storage_class]" value="ocs-storagecluster-ceph-rbd"/>
      <property name="dd_tags[cni]" value="OVNKubernetes"/>
      <property name="dd_tags[ip_stack]" value="dual"/>
      <property name="dd_tags[arch]" value="amd64"/>
      <property name="dd_tags[marker]" value="tier2 and network"/>
      <property name="dd_tags[team]" value="CNV Network"/>
      <property name="dd_tags[tier]" value="2"/>
    </properties>
    <testcase classname="tests.network.test_connectivity" name="test_ping_vm"
              time="45" file="tests/network/test_connectivity.py">
      <properties>
        <property name="dd_tags[test.marker.amd64]" value="true"/>
        <property name="dd_tags[test.marker.network]" value="true"/>
        <property name="dd_tags[test.marker.tier2]" value="true"/>
        <property name="dd_tags[polarion_id]" value="CNV-1234"/>
      </properties>
    </testcase>
    <testcase classname="tests.network.test_connectivity" name="test_migration_bridge_network"
              time="128.4" file="tests/network/test_connectivity.py">
      <properties>
        <property name="dd_tags[test.marker.amd64]" value="true"/>
        <property name="dd_tags[test.marker.gating]" value="true"/>
        <property name="dd_tags[test.marker.network]" value="true"/>
        <property name="dd_tags[test.marker.tier2]" value="true"/>
        <property name="dd_tags[polarion_id]" value="CNV-5678"/>
        <property name="dd_tags[tfa.classification]" value="product_bug"/>
      </properties>
      <failure type="Product Bug" message="migration stalled at 30%">Product Bug: migration stalled at 30%</failure>
    </testcase>
  </testsuite>
</testsuites>
```

Schema details:

- `<testsuite name timestamp>` — `timestamp` is UTC ISO-8601
  (`YYYY-MM-DDTHH:MM:SSZ`). Suite-level counts (`tests`, `failures`,
  `skipped`, and `errors` — always `0`) reflect the collected verdicts;
  `time` is the sum of the per-test durations.
- Optional suite-level `<properties>` with up to 18 `dd_tags[...]` tags,
  emitted in canonical order: `cnv_xy_version`, `cnv_version`,
  `hco_bundle_version`, `ocp_version`, `cnv_channel`, `iib_image`,
  `job_name`, `job_display_name`, `cluster`, `cluster_domain`, `cluster_id`,
  `storage_class`, `cni`, `ip_stack`, `arch`, `marker`, `team`, `tier`.
  `job_name` is always set (prompted or `--job-name`) and `job_display_name`
  defaults to `job_name`; `team` and `tier` are only emitted when explicitly
  passed via `--team` / `--tier`; the rest are filled from `--from-cluster`,
  the tag override flags, or `-m` / `--marker` (see
  [Cluster-derived tags](#cluster-derived-tags---from-cluster) for the
  per-tag sources). Datadog only ingests properties named `dd_tags[key]`;
  tag keys are sanitized to Datadog's allowed identifier character set
  (`[A-Za-z0-9_.:/@+-]`, other characters are replaced with `_`), while tag
  values strip XML-illegal control characters and lone surrogates, collapse
  newline/tab runs to single spaces, and trim outer whitespace while
  preserving internal spaces (e.g. `"CNV Network"`, `"tier2 and network"`),
  since `datadog-ci` reads `<property>` XML attributes natively.
- `<testcase classname name time file>` — `classname`/`name` are split from
  the pytest node ID the same way pytest's own junitxml plugin does, so
  Datadog derives the same test identity; `time` is the real measured
  wall-clock duration of the verdict prompt (from test display to verdict);
  `file` is the repository-relative test file path.
- Optional per-testcase `<properties>`:
  - `dd_tags[test.marker.<name>]="true"` for each resolved per-test marker:
    the test's explicit markers minus plumbing (`manual`, `parametrize`,
    `usefixtures`, `polarion`, `jira`, `skip`, `skipif`, `xfail`, `order`,
    `dependency`, `filterwarnings`, `tryfirst`, `trylast`, `timeout`), plus
    the implicit `conftest.py` team marker inferred from the directory under
    `tests/` (e.g. `tests/network/...` → `network`), plus `tier2` unless an
    excluding marker is present (e.g. `tier3`, `destructive`, `install`),
    plus the cluster `arch` (unless `multi`).
  - `dd_tags[polarion_id]` when the test has a `@pytest.mark.polarion` ID.
  - `dd_tags[tfa.classification]` on failures, mapped from the defect label
    (Product Bug → `product_bug`, Automation Bug → `code_issue`,
    System Issue → `infrastructure`, To Investigate / No Defect → `unknown`).
- `<failure type message>` for failed tests (`type` is the defect label,
  `message` the tester's comment) and `<skipped>` for skipped ones (with an
  optional `message` attribute when a comment is present).
- The UTF-8 encoded file must stay under **50 MiB** (the Datadog intake cap);
  writing at or above the cap fails before any file is produced.

The Jenkins upload job supplies upload-side metadata on its end — `manual`,
`label`, `upload_source`, `uploaded_by`, `owner`, `build_number`, and
`build_url` — so those tags are never emitted in the generated XML. `team`
and `tier` appear in the XML only when passed explicitly.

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
