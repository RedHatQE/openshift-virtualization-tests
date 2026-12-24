# OpenShift Virtualization Network Tests (`sig-network`)

Product integration and functional tests for OpenShift Virtualization networking features, maintained by `sig-network`.

## Directory & Related Code Layout

Networking test code is organized across four locations by reuse scope:

| Path | Purpose |
| --- | --- |
| `tests/network/<feature>/` | Feature test suites (`test_<functionality>.py`), feature-local `conftest.py` fixtures, and suite-local helper modules. |
| `tests/network/libs/` | Shared network test libraries, VM builders, connectivity helpers, and typed CRD wrappers (e.g., `connectivity.py`, `vm_factory.py`). |
| `tests/fixtures/network/` | Shared network pytest fixtures registered via `pytest_plugins` in the root `conftest.py`. |
| `libs/net/` | Cross-team, strictly-typed network primitives (e.g., `traffic_generator.py`). |

---

## VM Network Interface Terminology

### Two-Layer Model

A VM network interface involves two distinct, independent layers:

1. **CNI** — the Kubernetes pod-level plugin that configures the pod's network interface.
2. **Network binding** — the KubeVirt mechanism that wires the VM's interface through the pod interface to the node.

### Standard Phrasing

When both layers need to be stated explicitly:

```text
<primary/secondary> network using <binding> network binding to connect to the node through <CNI> CNI
```

### Known Combinations

The following are established combinations in this project. Use the shorthand name in STD docstrings — spelling out binding and CNI is not required unless the test is specifically about that layer.

| Shorthand | Primary/Secondary | Binding | CNI |
| --- | --- | --- | --- |
| localnet | secondary | bridge | OVN-K |
| Linux bridge | secondary | bridge | Linux Bridge |
| UDN | primary | l2bridge plugin | OVN-K |
| pod network | primary | masquerade | OVN-K |
| SR-IOV | secondary | SR-IOV | SR-IOV |

Binding and CNI may be omitted when the combination is unambiguous from context (e.g., the test directory name already implies the CNI). The full standard phrasing is required when the combination is non-standard, novel, or when clarity demands it.

---

## General Lab Configurations

### VLAN

The supported VLAN tag range in Red Hat QE labs is `1000-1019`.

On IBM clusters where VLAN tags vary, pass them via pytest testconfig:

```bash
--tc=vlans:861,978,1138
```

VLAN-dependent tests are marked with `@pytest.mark.vlan` (exempt from `special_infra`) and can be excluded on clusters without VLAN trunking via `-m "not vlan"`.

### Multi-NIC

Tests requiring multiple host NICs are automatically marked with `@pytest.mark.multi_nic` (exempt from `special_infra`) during pytest collection when they depend on `nodes_available_nics` (via `hosts_common_available_ports` or `worker_nodes_ipv4_false_secondary_nics`).

`multi_nic` tests (and `network_sanity`) require at least two common available secondary NICs (`hosts_common_available_ports`).

- On clusters with fewer than two free secondary NICs (including single-NIC clusters and 2-NIC clusters with only 1 free secondary NIC), exclude multi-NIC tests with `-m "not multi_nic"`.
- On those clusters without VLAN trunking, exclude both with `-m "not multi_nic and not vlan"`.
- `@pytest.mark.single_nic` is deprecated and kept only for backward compatibility until existing lanes migrate to `-m "not multi_nic"`; do not add it to new tests.

---

## Documentation & References

### Repository & Test-Design Guides

- [`CONTRIBUTING.md`](CONTRIBUTING.md) — `sig-network` conventions for code placement, helpers, waiting/polling, connectivity verification, fixtures, and assertions.
- [`bgp/README.md`](bgp/README.md) & [`bgp/evpn/README.md`](bgp/evpn/README.md) — External FRR router setup and BGP/EVPN test topologies.
- [`docs/SOFTWARE_TEST_DESCRIPTION.md`](../../docs/SOFTWARE_TEST_DESCRIPTION.md) — Mandatory STP → STD → implementation workflow and docstring format.
- [SIG-Network STPs (`openshift-virtualization-tests-design-docs`)](https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/tree/main/stps/sig-network) — Software Test Plans and templates defining feature test scenarios.
- [`docs/CODE_ORGANIZATION.md`](../../docs/CODE_ORGANIZATION.md) & [`docs/CODING_AND_STYLE_GUIDE.md`](../../docs/CODING_AND_STYLE_GUIDE.md) — Repository-wide layout, imports, fixtures, and Python style standards.
- [`AGENTS.md`](AGENTS.md) — Task-based context index for AI coding and review tools.

### Upstream & Product Documentation

- [KubeVirt User Guide — Virtual Machine Networking](https://kubevirt.io/user-guide/network/interfaces_and_networks/) — Upstream VM interface bindings, Multus, masquerade, SR-IOV, and network specs.
- [KubeVirt Enhancement Proposals (VEPs)](https://github.com/kubevirt/enhancements) — Upstream feature design proposals.
- [OpenShift Virtualization Networking Documentation](https://docs.redhat.com/en/documentation/red_hat_openshift_virtualization/latest/plan-conditional_virt_choose_a_vm_networking_topology) — Product networking architecture, supported topologies, and configuration.
- [OVN-Kubernetes UserDefinedNetwork API Specification](https://ovn-kubernetes.io/master/api-reference/userdefinednetwork-api-spec/) — `UserDefinedNetwork` and `ClusterUserDefinedNetwork` (Layer2, Localnet, EVPN) schemas.
- [NMState YAML API Reference](https://nmstate.io/devel/yaml_api.html) — Node `desiredState` schema used in `NodeNetworkConfigurationPolicy`.
