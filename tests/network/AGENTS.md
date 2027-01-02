# Network Tests — Agent Context Index

Applies to `tests/network/` (and shared network code in `tests/fixtures/network/` and `libs/net/`). Root [`AGENTS.md`](../../AGENTS.md) and repository pre-commit hooks apply in full.

## When to Load Supporting Documentation

Load only the document(s) matching your current task:

- **Orientation, directory layout, VM network interface terminology (CNI vs. binding shorthand), lab VLAN and multi-NIC requirements, and upstream/product references** — read [`README.md`](README.md) when writing or reviewing STPs, STDs, docstrings, or [cluster setup](README.md#general-lab-configurations).
- **Test design, connectivity check selection (`poll_tcp_connectivity` vs. `client_server_active_connection` vs. `ContinuousPing`), IP-family parametrization, test dependencies, and [NMState fixtures](CONTRIBUTING.md#nmstate-dependent-fixtures--markers)** — read [`CONTRIBUTING.md`](CONTRIBUTING.md) [§4 Designing Network & Connectivity Tests](CONTRIBUTING.md#4-designing-network--connectivity-tests).
- **Code placement (`tests/network/libs/` vs. `libs/net/`), VM builders, spec dataclasses, `@retry` polling, leak-safe context managers, fixtures, logging, assertion ownership, and naming** — read [`CONTRIBUTING.md`](CONTRIBUTING.md) [§1][placement], [§2][helpers], [§3][waiting], [§5][fixtures] and [§6][naming] when writing or reviewing Python code.
- **BGP and EVPN test topologies (external FRR pod router, L2/L3 VNIs)** — read [`bgp/README.md`](bgp/README.md) and [`bgp/evpn/README.md`](bgp/evpn/README.md) when working under `tests/network/bgp/` or `tests/network/libs/bgp.py`.

[placement]: CONTRIBUTING.md#1-code-placement--reuse
[helpers]: CONTRIBUTING.md#2-helper--library-design
[waiting]: CONTRIBUTING.md#3-waiting-polling--context-managers
[fixtures]: CONTRIBUTING.md#5-fixtures-logging-exceptions--assertions
[naming]: CONTRIBUTING.md#6-naming
