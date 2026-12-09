"""
Primary UDN Connectivity After Live Migration Between RHCOS 9 and RHCOS 10 Worker Nodes

STP:
https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-virt/dual-stream-cluster-rhcos9-rhcos10/network.md

Markers:
    - mixed_os_nodes
"""

import pytest

from libs.net.traffic_generator import is_tcp_connection
from libs.vm.affinity import new_node_affinity
from utilities.constants.cluster import RHCOS9_WORKER_LABEL
from utilities.virt import migrate_vm_and_verify


@pytest.mark.mixed_os_nodes
@pytest.mark.ipv4
@pytest.mark.incremental
class TestConnectivity:
    """
    Preconditions:
        - Server VM connected to a primary UDN
        - Client VM connected to a primary UDN, running on an RHCOS 9 worker node
        - Active TCP connection established from the client VM to the server VM
    """

    def test_connectivity_preserved_during_server_migration_to_rhcos10(
        self,
        admin_client,
        udn_server_vm,
        udn_active_tcp_connection,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-77027 # <skip-jira-utils-check>
        Polarion: CNV-15952

        Test that an active TCP connection over a primary UDN
        is preserved when the server VM migrates from an RHCOS 9 node to an RHCOS 10 node.

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-virt/dual-stream-cluster-rhcos9-rhcos10/network.md

        Preconditions:
            - Server VM connected to a primary UDN, running on an RHCOS 9 worker node
            - Client VM connected to a primary UDN, running on an RHCOS 9 worker node
            - Active TCP connection established from the client VM to the server VM

        Steps:
            1. Live migrate the server VM to the RHCOS 10 node

        Expected:
            - The active TCP connection from the client VM to the server VM is preserved during the migration
        """
        udn_server_vm.set_template_affinity(affinity=new_node_affinity(key=RHCOS9_WORKER_LABEL, exists=False))
        migrate_vm_and_verify(vm=udn_server_vm, client=admin_client)
        client, server = udn_active_tcp_connection
        assert is_tcp_connection(server=server, client=client), (
            f"TCP connection lost after migrating {udn_server_vm.name} to RHCOS 10 node"
        )

    def test_connectivity_preserved_during_server_migration_to_rhcos9(
        self,
        admin_client,
        udn_server_vm,
        udn_active_tcp_connection,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-77027 # <skip-jira-utils-check>
        Polarion: CNV-15965

        Test that an active TCP connection over a primary UDN
        is preserved when the server VM migrates from an RHCOS 10 node to an RHCOS 9 node.

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-virt/dual-stream-cluster-rhcos9-rhcos10/network.md

        Preconditions:
            - Server VM connected to a primary UDN, running on an RHCOS 10 worker node
            - Client VM connected to a primary UDN, running on an RHCOS 9 worker node
            - Active TCP connection established from the client VM to the server VM

        Steps:
            1. Live migrate the server VM to the RHCOS 9 node

        Expected:
            - The active TCP connection from the client VM to the server VM is preserved during the migration
        """
        udn_server_vm.set_template_affinity(affinity=new_node_affinity(key=RHCOS9_WORKER_LABEL, exists=True))
        migrate_vm_and_verify(vm=udn_server_vm, client=admin_client)
        client, server = udn_active_tcp_connection
        assert is_tcp_connection(server=server, client=client), (
            f"TCP connection lost after migrating {udn_server_vm.name} back to RHCOS 9 node"
        )
