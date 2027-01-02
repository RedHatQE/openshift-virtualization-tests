# Contributing to Network Tests (`sig-network`)

This guide supplements the repository-wide [`docs/CODING_AND_STYLE_GUIDE.md`](../../docs/CODING_AND_STYLE_GUIDE.md), [`docs/CODE_ORGANIZATION.md`](../../docs/CODE_ORGANIZATION.md), [`docs/SOFTWARE_TEST_DESCRIPTION.md`](../../docs/SOFTWARE_TEST_DESCRIPTION.md), and root [`AGENTS.md`](../../AGENTS.md) with `sig-network` conventions for writing and reviewing network tests, fixtures, and helpers.

For VM network terminology (CNI vs. binding shorthand), lab VLAN configuration, and upstream/product references, see [`README.md`](README.md).

---

## 1. Code Placement & Reuse

Search existing helpers before writing new code, and remove the original copy whenever extracting logic to a shared module:

1. **Feature-local (`tests/network/<feature>/`)** — Keep helpers used by a single feature suite inside that feature directory alongside `conftest.py`. Never import helpers sideways from another feature suite (e.g., `from tests.network.<other_feature>...`); promote shared logic instead.
   For new features or newly extracted helpers, the network team prefers
   `lib<feature>.py` with a short domain name (e.g., `libattach.py`).
   The [repository guide](../../docs/CODE_ORGANIZATION.md) specifies
   `utils.py`. Keep existing filenames unless refactoring the suite.
2. **Network-shared (`tests/network/libs/`)** — Place helpers, builders, and typed wrappers reused across multiple `tests/network/` suites here (e.g., `connectivity.py`, `vm_factory.py`, `localnet.py`, `cluster_user_defined_network.py`, `bgp.py`, `stuntime.py`).
3. **Repo-wide primitives (`libs/net/`, `libs/vm/`)** — Place foundational building blocks reused beyond `tests/network/` here. Prefer `tests/network/libs/` and `libs/net/` over adding new helpers to `utilities/network.py`.

Stricter `mypy` type checking is enforced via `pyproject.toml` on `libs.*`, `tests.network.libs.*`, and `tests.network.localnet.*`.

### VM Builders & Default Interfaces

- **Search by behavior before adding a builder:** Check suite-local helpers and fixtures, shared domain modules, `tests/network/libs/vm_factory.py`, `tests/network/libs/localnet.py`, and `libs/vm/factory.py`. Promote a builder to `tests/network/libs/` only when more than one suite consumes it.
- **Know which interfaces a builder wires:**
  - `libs/vm/factory.py` (`base_vmspec()`, `fedora_vm()`) and `localnet_vm()` attach **only** the `networks` and `interfaces` passed by the caller. A VM created with only a secondary Multus network has **no** primary pod network.
  - Legacy `VirtualMachineForTests` with `fedora_vm_body()` includes a `default` masquerade pod interface and appends secondary interfaces.
  - In a typical Fedora guest, a lone secondary interface may be `eth0`,
    or `eth1` when the pod interface is present. Resolve the name from VMI
    status or explicit guest configuration before binding traffic. For
    example, [`base_sriov_vm()`](sriov/libsriov.py) renames it to `sriov1`.

### Resource Wrappers & Typed Spec Dataclasses

- **Use wrapper methods directly:** Do not re-implement helpers already provided by `ocp_resources` or `libs/net/` — for example, use `vm.vmi.wait_for_condition(...)` and `nncp.wait_for_status_success()` (`NodeNetworkConfigurationPolicy` uses `Available` and `Degraded` conditions; see `libs/net/nodenetworkconfigurationpolicy.py`).
- **Model complex CRD / cloud-init specs as data-only `@dataclass` types:** Serialize specs via `asdict(..., dict_factory=dict_normalization_for_dataclass)` (see `tests/network/libs/cluster_user_defined_network.py`, `tests/network/libs/cloudinit.py`, and `libs/net/nodenetworkconfigurationpolicy.py`). Keep spec dataclasses free of methods.
- **Subclassing vs. missing CRDs:** Subclassing an *installed* `ocp_resources` class to accept typed dataclass specs (as `ClusterUserDefinedNetwork` and `NodeNetworkConfigurationPolicy` do) is expected. Never create a local `Resource` or `NamespacedResource` subclass for a missing CRD kind — contribute the wrapper upstream to `openshift-python-wrapper` first.

---

## 2. Helper & Library Design

- **One coherent workflow per helper:** Typed parameters that configure a single operation (`ip_family`, `expect_connectivity`, `bind_dev`, `maximum_segment_size`, or `port` when port handling is under test) are encouraged. Split boolean flags that chain separate lifecycle actions (e.g., creating a VM and optionally migrating it).
- **Hide traffic-tool plumbing behind intent-based APIs:** Encapsulate CLI flags and process management (`iperf3`, `ping`, background PIDs) inside helpers like `TcpServer`, `VMTcpClient`, `ContinuousPing`, and `poll_tcp_connectivity` so backends can change without touching tests. Keep internal attributes private unless callers need them.
- **Accept minimal, exact inputs:** Take a plain value (`dst_ip: str`, `iface_name: str`) when that is all the operation needs, or pass the existing resource (`vm: BaseVirtualMachine`) when status, metadata, or client context is required. Never re-instantiate a resource object the caller already holds, and keep resource label/selector constants in the module or factory that owns the resource.
  Omit unused options, arguments derivable from other inputs, and
  unrestricted `**kwargs`.
- **Composition, module-level helpers, and `Self`:** Prefer composition and module-level `_private_helper` functions over class inheritance or nested functions without closure state. Annotate self-returning methods (such as `__enter__`) with `typing.Self` (see `libs/net/traffic_generator.py`).
  Extract shared domain logic. Repeated trivial construction or delegation
  alone does not justify a new abstraction.

---

## 3. Waiting, Polling & Context Managers

### Prefer `@retry` with Explicit `exceptions_dict`

When polling a predicate or helper, prefer `@retry` from `timeout_sampler` over hand-written `TimeoutSampler` loops so wait policy stays with the function definition.

Always pass `exceptions_dict={}` (or the exact transient exception types expected during polling). Omitting `exceptions_dict` defaults to `{Exception: []}`, which silently retries programming bugs (`AttributeError`, `KeyError`, unexpected API errors) until `wait_timeout` expires:

```python
from timeout_sampler import retry


# TcpServer in libs/net/traffic_generator.py
@retry(wait_timeout=30, sleep=2, exceptions_dict={})
def _ensure_is_running(self) -> bool:
    return self.is_running()
```

- **Size timeouts to the operation:** Match `wait_timeout` and `sleep` to realistic convergence times.
- **Poll after async actions:** Wait for the expected state transition rather than asserting immediately after triggering an asynchronous change.

### Leak-Safe Context Managers

If an exception occurs inside `__enter__`, Python does **not** invoke that object's `__exit__`. When a helper starts multiple live resources (e.g., starting `TcpServer` on one VM and connecting `VMTcpClient` from another), compose nested `with` blocks inside a `@contextmanager` generator (or `ExitStack`) so the server stops if client setup fails.

```python
@contextmanager
def active_session(
    client_vm: BaseVirtualMachine, server_vm: BaseVirtualMachine, server_ip: str
) -> Iterator[VMTcpClient]:
    with TcpServer(vm=server_vm, port=IPERF_SERVER_PORT, bind_ip=server_ip):
        with VMTcpClient(vm=client_vm, server_ip=server_ip, server_port=IPERF_SERVER_PORT) as client:
            yield client
```

---

## 4. Designing Network & Connectivity Tests

### Match Connectivity Checks to the Claimed Behavior

Select the traffic helper that proves the exact STP/STD claim and guarantees traffic traverses the intended network path:

- **Enforce the intended interface/path:** When VMs have multiple interfaces or share subnets across NICs, bind sockets to the target guest device (`client_bind_dev` / `server_bind_dev` in `poll_tcp_connectivity` or `bind_dev` in `TcpServer`/`VMTcpClient`) so ECMP or primary-network routing cannot mask a broken secondary path.
- **Choose the right check for the scenario:** TCP and ICMP checks can coexist when the scenario calls for both.
  - *Reachability or new TCP connection:* `poll_tcp_connectivity` (`tests/network/libs/connectivity.py`).
  - *Preserved TCP session across a disruption (live migration, upgrade, NAD/network update):* `client_server_active_connection` + `is_tcp_connection` (`libs/net/traffic_generator.py`). Never describe a newly established post-disruption connection as "preserved".
  - *Connectivity gap / stuntime measurement:* continuous ICMP via `ContinuousPing` / `measure_stuntime` (`tests/network/libs/stuntime.py`).
- **Jumbo-frame / MTU end-to-end path:** Configure the target MTU across every hop on the tested path (node NIC/bridge NNCP, NAD/CUDN `mtu`, and guest interface — including inter-node links when VMs run on separate nodes) and verify that packets of the intended size traverse the path without fragmentation.
  The [localnet test](localnet/test_jumbo_frames.py) uses `ping -M do`
  with a payload equal to the MTU minus the IP and ICMP header sizes.
  TCP MSS alone is an upper bound and allows smaller segments.
- **Verify behavior, not generated text:** Assert working connectivity, isolation, or condition state rather than matching internal generated config strings. Test directly between VMs unless `Service` or `EndpointSlice` behavior is what is under test.

### Test Structure, Dependencies & Parametrization

- Group scenarios by functionality in `test_<functionality>.py`. Use a class
  when tests share fixture scope, parametrization, markers or context.
  Avoid classes that only group otherwise independent tests.
- **Setup → action → verification:** Align test verdicts with the STD `Expected:` section. Confirming baseline connectivity before a disruption (e.g., opening an active TCP connection before migrating) is part of setup, not a separate test verdict.
- **Keep tests independent where possible:** Use shared fixtures for resource dependencies. When a scenario genuinely requires cross-test state:
  - Use `@pytest.mark.incremental` for ordered steps within a single test class.
  - Use `@pytest.mark.dependency` for cross-class or session-scoped chains (such as pre- and post-upgrade tests in `tests/network/upgrade/`).
  - Add a short comment explaining *why* the tests depend on prior execution.
- **Single parametrized test across IP families:** Use one `test_*` function with `@pytest.mark.parametrize("ip_family", ...)` rather than separate `test_*_ipv4` and `test_*_ipv6` functions. When a feature does not yet support IPv6 (for example, EVPN VTEPs are currently IPv4-only), omit the IPv6 parameter and reference the tracking Jira ticket instead of skipping at runtime.

### NMState-Dependent Fixtures & Markers

Tests whose fixture graph includes `nmstate_dependent_placeholder` (`tests/fixtures/network/nmstate.py`) automatically receive `@pytest.mark.nmstate` at collection time (`utilities/pytest_utils.py`) across the repository.
Under `tests/network/`, the `network_sanity` session fixture checks that
`openshift-nmstate` exists and its pods are running for marked tests.
Verify that the target cluster supports the required network configuration.

- **Do not** add `@pytest.mark.nmstate` manually to tests.
- **Any new fixture** that creates or queries NMState resources (`NNCP`, `NNCE`, `NNS`) **must** include `nmstate_dependent_placeholder` in its fixture dependencies, directly or transitively, so consumers are automatically marked.
- For a requirement marker in `_SPECIAL_INFRA_REQUIRED_MARKERS` in the
  [test hook](../../scripts/pre_commit_hooks/check_test_basics.py), declare
  a covering `@pytest.mark.special_infra` on the test or class, or use
  `pytest.mark.special_infra` in the module's `pytestmark`.

---

## 5. Fixtures, Logging, Exceptions & Assertions

- **Avoid pass-through fixtures:** Do not create fixtures that only forward another fixture or read an attribute off it (e.g., use `service.instance.spec.clusterIP` directly instead of a `service_ip` fixture). Fixtures should provide setup/teardown, parametrization, scope boundaries, or dependency tracking (like `nmstate_dependent_placeholder`).
- **Raise exceptions in prerequisite fixtures:** Express environment/precondition checks via explicit fixture dependencies or `@pytest.mark.usefixtures` (do not add new `autouse=True` fixtures), and `raise` a descriptive exception on failure. Keep `assert` out of fixtures so setup errors identify the failed prerequisite and test verdicts remain separate.
- **Log inside the helper performing the action:** Place `LOGGER.info(...)` calls in the helper or resource method that mutates state or waits for a condition (e.g., `add_pod_interface_and_network(vm=vm)`) rather than repeating logs across fixtures and test bodies. Avoid logging full guest/process output on every poll iteration.
- **Separate operational errors, observations, and test verdicts:**
  - *Operational helpers* **raise** specific domain exceptions (e.g.,
    `IpNotFoundError`, `VMInterfaceStatusNotFoundError`) with contextual
    error messages. Avoid storing unused attributes on custom exceptions.
    For lookups, follow the [root rules](../../AGENTS.md#resource-clients).
    Let informative wrapper exceptions propagate and handle optional
    results consistently.
  - *Observation helpers* **return** values (`bool` or data) for callers to inspect.
  - *Test verdicts* live in `test_*` bodies or in clearly named `assert_*` helpers that express a domain verdict, share assertion logic or add useful diagnostics (e.g., `assert_restart_required_condition_not_set` in `tests/network/primary_network/attach_primary/libattach.py`). Do not wrap `@retry` waiters like `poll_tcp_connectivity` (which already succeed or raise `TimeoutExpiredError`) in trivial `assert_*` wrappers, and always `assert` plain boolean helpers that can return `False`.

---

## 6. Naming

- Name resources and fixtures with nouns that describe their role for all
  consumers (e.g., `client_vm` or `non_migratable_vm`).
- Name actions with verbs (e.g., `add_pod_interface_and_network`). Omit
  prefixes the module already supplies.
- Include units in names such as `timeout_sec` and `interval_sec`.
