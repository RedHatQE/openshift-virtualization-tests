# NMState Network Tests

Domain-specific guidance for `tests/network/`.

## NMState-Dependent Tests

NMState-dependent tests are identified by the `nmstate_dependent_placeholder` fixture and marked dynamically. Before running them, the network session check verifies that the `openshift-nmstate` namespace exists and its pods are running; do not assume the operator is available without checking the target cluster.

- The `nmstate` marker is added automatically for tests that depend on NMState fixtures.
- Verify the target cluster's NMState installation and supported network configuration before running these tests.

## Multi-NIC Tests

Multi-NIC tests are identified by dependency on the `nodes_available_nics` fixture and dynamically marked `multi_nic` by `mark_multi_nic_tests` during collection. Before running them, `_verify_multi_nic` in `network_sanity` verifies that the cluster has the required common available secondary NICs.

- The `multi_nic` marker is added automatically; do not add `@pytest.mark.single_nic` to new tests.
- See `tests/network/README.md` for NIC requirements and marker filtering guidance (`-m "not multi_nic"`).
