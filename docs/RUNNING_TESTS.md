## Running the tests

### NOTE - Running chaos tests

`chaos` tests disrupt the cluster in different ways in order to build confidence in the robustness of `OpenShift Virtualization`.

To run the chaos tests:

```bash
uv run pytest <pytest_args> -m chaos
```

### Basic run of all tests

```bash
uv run pytest
```

To see optional CLI arguments run:

```bash
uv run pytest --help
```

### Using CLI arguments

CLI arguments can be passed to pytest by setting them in [pytest.ini](../pytest.ini).
You can either use the default pytest.ini file and pass CLI arguments or create a custom one.
For example, add the below under the `addopts` section:
```code
    --skip-artifactory-check
```

Then pass the path to the custom pytest.ini file to pytest:

```bash
uv run pytest -c custom-pytest.ini

```

### Running specific tests
To run a particular set of tests, you can use name pattern matching.
For example, to run all tests that contain `test_clone_windows_vm` or `test_migrate_vm` in their names:

```bash
uv run pytest <pytest_args> -k "test_clone_windows_vm or test_migrate_vm"
```

To run all network component tests:

```bash
uv run pytest <pytest_args> -m network
```

#### Selecting network IP version type tests

You can use marker matching to select tests based on their IP version type.
The available markers are: ipv4 and ipv6.
These markers are useful when running tests in an IPv4 or IPv6 single-stack cluster.

For example, to run only the IPV4 network tests:

```bash
uv run pytest -m "network and ipv4"
```

You can also run all IPV4 network tests in addition to all the other general
tests that are not specifically marked with IP version type marker:

```bash
uv run pytest -m "network and not ipv6"
```

### Skip cluster sanity checks
By default, cluster sanity checks are run to make cluster ready for tests.
To skip cluster sanity checks, pass `--cluster-sanity-skip-check` to skip all tests.
To skip specific node checks, pass `--cluster-sanity-skip-nodes-check`.
To skip specific storage checks, pass `--cluster-sanity-skip-storage-check`.
To skip virt specific checks, pass `--skip-virt-sanity-check`.
To skip tests which require access to internal images, pass `--skip-artifactory-check`.

Note: when an image is not mirrored to the `validation-os-images` namespace (or the `ImageRegistry` capability is unavailable, RBAC forbids the `ImageStreamTag` read, or the mirror's manifest/metadata architectures do not include the requested architecture), image resolution falls back to a digest-pinned external Quay image via `oc image info`. On disconnected clusters, populating/mirroring `validation-os-images` to avoid the external-registry dependency must also configure `system:image-puller` and `imagestreamtags` `get` RBAC in `validation-os-images` (see [Internal registry resolution](ARCHITECTURE_SUPPORT.md#internal-registry-resolution)).


### Custom global_config to override the matrix value

To override the matrix value, you can create your own `global_config` file and pass the necessary parameters.

Example for AWS cluster:

`--tc-file=tests/global_config_aws.py --storage-class-matrix=px-csi-db-shared`

Example for SNO cluster:

`--tc-file=tests/global_config_sno.py --storage-class-matrix=lvms-vg1`

### Running tests on multi-arch / heterogeneous clusters

See [Multi-Architecture Clusters](MULTIARCH.md).

#### Running tests with an admin client instead of an unprivileged client
To run tests with an admin client only, pass `--tc=no_unprivileged_client:True` to pytest.


### Running tests using matrix fixtures

Matrix fixtures can be added in global_config.py.
You can run a test using a subset of a simple matrix (i.e flat list).

To run a test using a subset of a complex matrix (e.g list of dicts), you'll also need to add
the following to `openshift-virtualization-tests/conftest.py`

- Add `parser.addoption` under `pytest_addoption` (the name must end with `_matrix`)

Multiple keys can be selected by passing them with `,`

Available storage classes can be found in `global_config.py` under `storage_class_matrix` dictionary.

Example:

```bash
--storage-class-matrix=ocs-storagecluster-ceph-rbd-virtualization,hostpath-csi-basic
```
### Using matrix fixtures

Using matrix fixtures requires providing a scope.
Format:

```
<type>_matrix__<scope>__
```

Example:

```
storage_class_matrix__module__
storage_class_matrix__class__
```

### Using customized matrix fixtures

You can customize existing matrix with function logic.
For example, when tests need to run on storage matrix but only on storage
with snapshot capabilities.

Add a desired function logic to `pytest_matrix_utils.py`

```
def foo_matrix(matrix):
    <customize matrix code>
    return matrix
```

Example:

```
storage_class_matrix_foo_matrix__module__
storage_class_matrix_foo_matrix__class__
```


### jira integration
Pytest_jira plugin allows you to link tests to existing tickets.
To use the plugin during a test run, use '--jira.'
Issues are considered as resolved if their status appears in resolved_statuses (verified, release pending, closed),
that are set as an environment variable in openshift-virtualization-tests GitHub repository, and saved to the temporary file jira.cfg.
You can mark a test to be skipped if a Jira issue is not resolved.
Example:

```
@pytest.mark.jira("CNV-1234", run=False)
```

You can mark a test to be marked as xfail if a Jira issue is not resolved.
Example:

```
@pytest.mark.jira("CNV-1234")
```

To use jira plugin, you need to set the following environment variables:
```bash
export PYTEST_JIRA_URL=<url>
export PYTEST_JIRA_TOKEN=<your_token>
export PYTEST_JIRA_USERNAME=<email>    # email associated with the Jira account
```

The suite's own Jira helpers (`is_jira_open()`) prefer a Jira Cloud service account:

```bash
export PYTEST_JIRA_OAUTH_CLIENT_ID=<client id>        # from the service account's OAuth 2.0 credential
export PYTEST_JIRA_OAUTH_CLIENT_SECRET=<client secret>
export PYTEST_JIRA_CLOUD_ID=<cloud id>
```

Never paste the client secret or the cloud id into a log, an issue or a pull request.

## Additional options
There are other parameters that can be passed to the test suite if needed.

```bash
--tc-file=tests/global_config.py
--tc-format=python
--cpu-arch=amd64
--junitxml /tmp/xunit_results.xml
--jira
```

At collection finish, root [`conftest.py`](../conftest.py) invokes `attach_datadog_junit_markers` in [`utilities/pytest_utils.py`](../utilities/pytest_utils.py), which records each test's applied markers (excluding pytest built-in/plugin markers and internal ordering, plumbing, and ID markers) as Datadog JUnit XML properties (`dd_tags[test.marker.<name>]="true"`) when `--junitxml` is passed.

### Logging

Log file 'pytest-tests.log' is generated with the full pytest output in openshift-virtualization-tests root directory.
For each test failure cluster log is collected and stored under 'tests-collected-info'.


#### Setting log level in command line

To run a test with a log level that is different from the default,
use the --log-cli-level command line switch.
The full list of possible log level strings can be found here:
<https://docs.python.org/3/library/logging.html#logging-levels>

When the switch is not used, we set the default level to INFO.

Example:

```bash
--log-cli-level=DEBUG
```

To see verbose logging of a test run, add the following parameter:

```bash
uv run pytest <test_to_run> -o log_cli=true
```

### Must-gather and data collection
When you pass the `--data-collector` flag, **openshift-virtualization-tests** will gather must-gather archives, pexpect logs, and alert data for failure analysis. By default, collected logs land in:

- `tests-collected-info/` for local runs
- `/data/tests-collected-info/` for containerized runs (i.e., when you’ve exported the `CNV_TESTS_CONTAINER` environment variable)

```bash
uv run pytest <test_to_run> --data-collector
```

If you need to override the default output directory, use --data-collector-output-dir:

```bash
uv run pytest <test_to_run> \
  --data-collector \
  --data-collector-output-dir=<path/to/your/dir>
```

To skip must-gather collection on a given module or test, skip_must_gather_collection can be used:

```bash
pytest.mark.skip_must_gather_collection
```

## Remote Debugging

Set `CNV_REMOTE_PDB=1` to enable a remote [pdb](https://docs.python.org/3/library/pdb.html) debugger reachable over a socket,
for interactive debugging of test runs by humans or AI agents. Without the variable, debugging is completely disabled
and the helpers below are no-ops. (Feature ported from
[mtv-api-tests PR #733](https://github.com/RedHatQE/mtv-api-tests/pull/733) — source:
[mtv-api-tests README, Remote Debugging](https://github.com/RedHatQE/mtv-api-tests/blob/main/README.md) —
adapted to this repository.)

Run with `-s` so the listening message is not swallowed by pytest output capture, and when `pytest-xdist` is
installed, use a single worker (`-n 0`) when debugging — parallel xdist workers listen on distinct ports
(`4444 +` worker index), but a debugger session per worker is rarely what you want. (`pytest-xdist` is an
optional extra (`utilities-test`) and is absent from `--no-dev` container images and plain `uv sync`
environments without extras; omit `-n 0` when it is not installed, as pytest already runs single-process.)

### Trigger 1 — breakpoint in code

Temporarily insert a call where you want to stop (remove it when done):

```python
from utilities.debug import remote_breakpoint

remote_breakpoint()
```

Run the test; the process blocks at the call and waits for a debugger connection.

### Trigger 2 — post-mortem on failure

With `CNV_REMOTE_PDB=1` set, any test failure automatically opens a remote post-mortem session on the failing
traceback (no `--pdb` needed) — after must-gather collection, so diagnostics are captured before the session blocks.
If you pass `--pdb`, the local terminal debugger takes precedence.

### Attaching

```bash
host=127.0.0.1 port=4444  # from the run's "RemotePdb session open at <host>:<port>" line
nc "$host" "$port"        # or: rlwrap nc "$host" "$port" / telnet "$host" "$port"
```

Send `c` to continue the run. `q` — or dropping the connection — quits the debugger: at a code
breakpoint the current test fails with `BdbQuit` and the run continues; at a failure post-mortem the whole
test session exits (matching pytest's native `--pdb` quit behavior).

The debugger binds to a loopback address only (`127.0.0.1` unless `REMOTE_PDB_HOST` selects
another loopback address) — it is never exposed on the cluster network. To debug a run inside a
containerized/pod run, the pod must run with `CNV_REMOTE_PDB=1` — add it to the container `env`
(or prefix the pytest command with `CNV_REMOTE_PDB=1`) before starting the run. Then forward
the port:

> **Note:** `remote-pdb` is in the `dev` dependency group and is omitted from `--no-dev` container
> images. Before setting `CNV_REMOTE_PDB=1` in a pod or container run, install it with
> `uv pip install remote-pdb` — avoid `uv sync` in containers, because it can overwrite Git-commit
> dependency overrides installed at image build time. In a local checkout, install dev dependencies
> with `uv sync` (or `uv sync --all-extras --all-groups`). Without `remote-pdb` installed, the remote debugging
> helpers raise `ImportError`. Also omit `-n 0` in `--no-dev` container/pod runs: `pytest-xdist` is
> an optional extra (`utilities-test`) and is absent there (pytest already runs single-process
> without xdist).

`oc port-forward` must stay alive while the client connects — run it in the background (or a
separate terminal) as shown, and stop it when the session ends:

```bash
port=4444  # replace with the numeric listener port from the run's "RemotePdb session open at" line
oc port-forward -n "$pod_namespace" "pod/$pod_name" "$port:$port" &
forward_pid=$!
# Readiness must not open a TCP connection: RemotePdb accepts a single client, and a
# connecting probe (e.g. nc -z) would consume the debugger session. Inspect the local
# listening socket without connecting instead.
for _ in {1..30}; do
    if ! kill -0 "$forward_pid" 2>/dev/null; then
        echo "oc port-forward exited before becoming ready" >&2
        exit 1
    fi
    if ss -ltn 2>/dev/null | grep -q ":$port "; then
        break
    fi
    sleep 1
done
if ! kill -0 "$forward_pid" 2>/dev/null || ! ss -ltn 2>/dev/null | grep -q ":$port "; then
    echo "Timed out waiting for oc port-forward" >&2
    kill "$forward_pid" 2>/dev/null
    exit 1
fi
nc localhost "$port"
kill "$forward_pid"
```

`oc port-forward` without `-n` searches only your current namespace and will not find the pod.

Host and port can be overridden with `REMOTE_PDB_HOST` / `REMOTE_PDB_PORT`. The host must resolve to a
loopback address — non-loopback values are rejected with a `ValueError`, so the debugger can never be
exposed on the cluster network.

### AI agents

The repo ships an agent skill for driving debugger sessions — see [`skills/`](../skills/). It is not
auto-discovered: symlink it into your agent harness's skills directory manually (see
`skills/README.md`), and restart the session so the harness picks it up.

> **Note:** while a debugger session is attached, the test process is frozen but the cluster keeps moving —
> migrations and reconciliation continue server-side. Use the debugger for inspection; avoid long pauses inside
> migration polling loops.

## Network utility container

Check containers/utility/README.md

#### Run command on nodes

`ExecCommandOnPod` is used to run command on nodes

##### Example

`workers_utility_pods` and `control_plane_utility_pods` are fixtures that hold the pods.

```python
pod_exec = ExecCommandOnPod(utility_pods=workers_utility_pods, node=node)
out = pod_exec.exec(command=cmd, ignore_rc=True)
```


### Run basic tests on standard cluster
To run tests on a standard cluster configuration (more than 1 node is required), use the following command:

```bash
uv run pytest -m "conformance" --conformance-storage-class=<storage class name> --skip-artifactory-check
```

To run on single-node cluster, use the following command:
```bash
uv run pytest -m "conformance and sno" --conformance-storage-class <storage class name> --skip-artifactory-check
```

#### Running on a cluster with an unsupported storage_class:
Supported storage classes are mapped in [StorageClassConfig](../libs/storage/config.py).
An unsupported storage class can be used as well, and its configuration can be controlled via `--conformance-storage-class-config`.
If an attribute's value is not provided, the default value is used.

Supported storage class configuration:
```
     `access_mode` - allowed values: RWX, RWO, ROX. Default: RWO
     `volume_mode` - allowed values: Block, Filesystem. Default: Filesystem
     `online_resize` - allowed values: False, True. Default: False
     'snapshot' - allowed values: False, True. Default: False
     `wffc` - allowed values: False, True. Default: False
```

```bash
uv run pytest -m "conformance" --conformance-storage-class=<unsupported storage class name> --conformance-storage-class-config='volume_mode=Block,access_mode=RWO,snapshot=True,online_resize=True,wffc=False' --skip-artifactory-check
```
