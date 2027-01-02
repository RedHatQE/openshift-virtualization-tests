import copy
import logging

import pytest

from tests.install_upgrade_operators.relationship_labels.constants import (
    EXPECTED_RELATED_OBJECTS_LABELS_DICT_MAP,
    EXPECTED_VIRT_DAEMONSETS_LABELS_DICT_MAP,
    EXPECTED_VIRT_DEPLOYMENTS_LABELS_DICT_MAP,
    EXPECTED_VIRT_PODS_LABELS_DICT_MAP,
    MANAGED_BY_LABEL_KEY,
)
from tests.install_upgrade_operators.relationship_labels.utils import (
    verify_component_labels_by_resource,
)
from utilities.constants.cluster import VERSION_LABEL_KEY
from utilities.constants.components import MANAGED_BY_LABEL_VALUE_OLM

pytestmark = [
    pytest.mark.post_upgrade,
    pytest.mark.sno,
    pytest.mark.gating,
    pytest.mark.arm64,
    pytest.mark.s390x,
    pytest.mark.conformance,
    pytest.mark.skip_must_gather_collection,
]
LOGGER = logging.getLogger(__name__)


@pytest.fixture(scope="class")
def expected_label_dictionary(hco_version_scope_class, request):
    """
    Populate each labels dict (RELATED_OBJECTS_LABELS_DICT_MAP / COMPONENT_LABELS_DICT_MAP)
    with updates cnv current version, deepcopy and return  updated expected labels dict
    """
    expected_labels_dict = request.param["expected_labels_dict"]
    updated_expected_labels_dict = copy.deepcopy(expected_labels_dict)
    for deployment_labels in updated_expected_labels_dict.values():
        deployment_labels[VERSION_LABEL_KEY] = hco_version_scope_class
    return updated_expected_labels_dict


@pytest.fixture(scope="class")
def expected_deployments_label_dictionary(expected_label_dictionary, operator_deployment_managed_by_label_value):
    """
    Expected labels of the operator Deployments with the managed-by value of the install kind. Only the Deployments
    differ between OLM v0 and v1: their pods keep the OLM v0 value, so the pods test keeps using the unchanged dictionary.
    """
    expected_deployments_labels = copy.deepcopy(expected_label_dictionary)
    for deployment_labels in expected_deployments_labels.values():
        if deployment_labels[MANAGED_BY_LABEL_KEY] == MANAGED_BY_LABEL_VALUE_OLM:
            deployment_labels[MANAGED_BY_LABEL_KEY] = operator_deployment_managed_by_label_value
    return expected_deployments_labels


class TestRelationshipLabels:
    @pytest.mark.parametrize(
        "expected_label_dictionary",
        [
            pytest.param(
                {"expected_labels_dict": EXPECTED_VIRT_DEPLOYMENTS_LABELS_DICT_MAP},
            ),
        ],
        indirect=True,
    )
    def test_verify_mismatch_relationship_labels_deployments(
        self, expected_deployments_label_dictionary, cnv_deployment_by_name
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-7261 # <skip-jira-utils-check>
        Polarion: CNV-7190
        """
        verify_component_labels_by_resource(
            component=cnv_deployment_by_name,
            expected_component_labels=expected_deployments_label_dictionary,
        )

    @pytest.mark.parametrize(
        "expected_label_dictionary",
        [
            pytest.param(
                {"expected_labels_dict": EXPECTED_VIRT_DAEMONSETS_LABELS_DICT_MAP},
            ),
        ],
        indirect=True,
    )
    def test_verify_mismatch_relationship_labels_daemonsets(self, expected_label_dictionary, cnv_daemonset_by_name):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-7261 # <skip-jira-utils-check>
        Polarion: CNV-7269
        """
        verify_component_labels_by_resource(
            component=cnv_daemonset_by_name,
            expected_component_labels=expected_label_dictionary,
        )

    @pytest.mark.parametrize(
        "expected_label_dictionary",
        [
            pytest.param(
                {"expected_labels_dict": EXPECTED_VIRT_PODS_LABELS_DICT_MAP},
            ),
        ],
        indirect=True,
    )
    def test_verify_mismatch_relationship_labels_pods(self, expected_label_dictionary, cnv_pods_by_type):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-7261 # <skip-jira-utils-check>
        Polarion: CNV-10307
        """
        for pod in cnv_pods_by_type:
            verify_component_labels_by_resource(
                component=pod,
                expected_component_labels=expected_label_dictionary,
            )

    @pytest.mark.parametrize(
        "expected_label_dictionary",
        [
            pytest.param(
                {"expected_labels_dict": EXPECTED_RELATED_OBJECTS_LABELS_DICT_MAP},
            ),
        ],
        indirect=True,
    )
    def test_verify_relationship_labels_hco_components(
        self,
        expected_label_dictionary,
        ocp_resource_by_name,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-7261 # <skip-jira-utils-check>
        Polarion: CNV-7189
        """
        verify_component_labels_by_resource(
            component=ocp_resource_by_name,
            expected_component_labels=expected_label_dictionary,
        )
