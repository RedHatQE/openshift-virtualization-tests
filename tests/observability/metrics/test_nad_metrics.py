"""
NAD metric and cluster-level recording rule tests

Validates, on a live cluster, the NetworkAttachmentDefinition metric
kubevirt_network_attachment_definition_info and the cluster-level recording rule
cluster:kubevirt_network_attachment_definition_info:sum. Per-CNI label derivation and recording
rule aggregation logic are covered by unit and promtool tests in
kubevirt/kubevirt-observability-controller and are out of scope here.

Tests that restart the observability controller, or that rely on a NAD configuration being unique on the cluster,
must not run in parallel with other tests that create NADs or VMs on secondary networks.

Jira: https://redhat.atlassian.net/browse/CNV-101420  # <skip-jira-utils-check>
"""

import pytest


@pytest.mark.manual
def test_nad_metric_reports_linux_bridge_configuration():
    """
    Test that the NAD metric reports the configuration of a Linux bridge NAD.

    Jira: https://redhat.atlassian.net/browse/CNV-101420  # <skip-jira-utils-check>

    Preconditions:
        - Linux bridge NAD with static IPAM and a VLAN

    Steps:
        1. Wait for the NAD metric to be updated
        2. Query the NAD metric for the Linux bridge NAD

    Expected:
        - The metric series for the NAD has the CNI type, IPAM type and VLAN of the NAD configuration
    """


test_nad_metric_reports_linux_bridge_configuration.__test__ = False


@pytest.mark.manual
def test_nad_metric_reports_primary_udn_role():
    """
    Test that the NAD metric reports the primary UDN role for a NAD created by a primary user
    defined network.

    Jira: https://redhat.atlassian.net/browse/CNV-101420  # <skip-jira-utils-check>

    Preconditions:
        - Namespace enabled for a primary user defined network
        - Primary layer2 user defined network with a subnet

    Steps:
        1. Wait for the NAD metric to be updated
        2. Query the NAD metric for the NAD created by the user defined network

    Expected:
        - The metric series for the NAD has the UDN role equal to primary
    """


test_nad_metric_reports_primary_udn_role.__test__ = False


@pytest.mark.manual
def test_nad_metric_separates_same_name_nads_in_different_namespaces():
    """
    Test that the NAD metric reports separate series for NADs with the same name in different
    namespaces.

    Jira: https://redhat.atlassian.net/browse/CNV-101420  # <skip-jira-utils-check>

    Preconditions:
        - Two Linux bridge NADs with the same name in two different namespaces

    Steps:
        1. Wait for the NAD metric to be updated
        2. Query the NAD metric for the NAD name

    Expected:
        - Two metric series are returned, one per namespace
    """


test_nad_metric_separates_same_name_nads_in_different_namespaces.__test__ = False


@pytest.mark.manual
def test_nad_metric_reflects_nad_configuration_update():
    """
    Test that the NAD metric reflects an update of the NAD configuration.

    Jira: https://redhat.atlassian.net/browse/CNV-101420  # <skip-jira-utils-check>

    Preconditions:
        - Linux bridge NAD with static IPAM
        - NAD metric reports the static IPAM type for the NAD

    Steps:
        1. Update the NAD configuration to remove the static IPAM
        2. Wait for the NAD metric to be updated

    Expected:
        - The metric series for the NAD has an empty IPAM type
    """


test_nad_metric_reflects_nad_configuration_update.__test__ = False


@pytest.mark.manual
def test_nad_metric_series_removed_after_nad_deletion():
    """
    Test that the NAD metric series is removed after the NAD is deleted.

    Jira: https://redhat.atlassian.net/browse/CNV-101420  # <skip-jira-utils-check>

    Preconditions:
        - Linux bridge NAD
        - NAD metric reports a series for the NAD

    Steps:
        1. Delete the NAD
        2. Wait until the NAD series is no longer reported by the NAD metric

    Expected:
        - A query of the NAD metric for the NAD returns no series
    """


test_nad_metric_series_removed_after_nad_deletion.__test__ = False


@pytest.mark.manual
def test_nad_metric_rebuilt_after_observability_controller_restart():
    """
    Test that the NAD metric is rebuilt after the observability controller restarts.

    Jira: https://redhat.atlassian.net/browse/CNV-101420  # <skip-jira-utils-check>

    Preconditions:
        - Linux bridge NAD and macvlan NAD
        - NAD metric reports a series for each NAD

    Steps:
        1. Restart the observability controller pod
        2. Wait for the observability controller pod to be ready
        3. Wait for the NAD metric to be updated

    Expected:
        - The NAD metric reports a series for each of the two NADs
    """


test_nad_metric_rebuilt_after_observability_controller_restart.__test__ = False


@pytest.mark.manual
def test_nad_metric_joins_with_vm_interface_metric():
    """
    Test that the NAD metric joins with the VM interface metric to identify the NAD of a VM
    secondary interface.

    Jira: https://redhat.atlassian.net/browse/CNV-101420  # <skip-jira-utils-check>

    Preconditions:
        - Linux bridge NAD
        - Running VM with a secondary interface attached to the NAD

    Steps:
        1. Wait for the NAD metric and the VM interface metric to be updated
        2. Run a query joining the kubevirt_vm_vnic_info metric with the NAD metric on namespace and network

    Expected:
        - The joined result carries the Linux bridge CNI type (cnv-bridge) of the NAD attached to the secondary interface
    """


test_nad_metric_joins_with_vm_interface_metric.__test__ = False


@pytest.mark.manual
def test_nad_recording_rule_counts_vm_per_nad_configuration():
    """
    Test that the NAD recording rule counts each VM once for the configuration of the NAD it is
    attached to, using metrics emitted on a live cluster.

    Jira: https://redhat.atlassian.net/browse/CNV-101420  # <skip-jira-utils-check>

    Preconditions:
        - Linux bridge NAD with static IPAM, being the only NAD with this configuration on the cluster
        - Two running VMs, each with one secondary interface attached to the Linux bridge NAD

    Steps:
        1. Wait for the NAD recording rule to be updated
        2. Query the NAD recording rule for the Linux bridge CNI type with static IPAM

    Expected:
        - The recording rule value equals 2
    """


test_nad_recording_rule_counts_vm_per_nad_configuration.__test__ = False


@pytest.mark.manual
def test_nad_recording_rule_decreases_after_vm_deletion():
    """
    Test that the NAD recording rule value decreases when a VM attached to a NAD is deleted.

    Jira: https://redhat.atlassian.net/browse/CNV-101420  # <skip-jira-utils-check>

    Preconditions:
        - Linux bridge NAD with static IPAM, being the only NAD with this configuration on the cluster
        - Two running VMs, each with one secondary interface attached to the Linux bridge NAD
        - NAD recording rule value for the Linux bridge CNI type with static IPAM equals 2

    Steps:
        1. Delete one of the VMs
        2. Wait for the NAD recording rule to be updated

    Expected:
        - The recording rule value for the Linux bridge CNI type with static IPAM equals 1
    """


test_nad_recording_rule_decreases_after_vm_deletion.__test__ = False


@pytest.mark.manual
def test_nad_recording_rule_drops_series_after_nad_deletion():
    """
    Test that the NAD recording rule no longer reports a NAD configuration after its only NAD is
    deleted.

    Jira: https://redhat.atlassian.net/browse/CNV-101420  # <skip-jira-utils-check>

    Preconditions:
        - Linux bridge NAD without IPAM, being the only NAD with this configuration on the cluster
        - Running VM with a secondary interface attached to the Linux bridge NAD
        - NAD recording rule reports a series for this configuration

    Steps:
        1. Delete the NAD
        2. Wait until the recording rule series for this configuration is no longer reported

    Expected:
        - The recording rule returns no series for the Linux bridge CNI type with no IPAM
    """


test_nad_recording_rule_drops_series_after_nad_deletion.__test__ = False
