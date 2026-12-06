from utilities.constants import Images

NUM_BLANK_DISKS = 3

CIRROS_QCOW2_IMG = f"{Images.Cirros.DIR}/{Images.Cirros.QCOW2_IMG}"
ALPINE_QCOW2_IMG = f"{Images.Alpine.DIR}/{Images.Alpine.QCOW2_IMG_VERSIONED}"

ADMIN_NAMESPACE_PARAM = {"use_unprivileged_client": False}

INTERNAL_HTTP_CONFIGMAP_NAME = "internal-https-configmap"
HTTPS_CONFIG_MAP_NAME = "https-cert"
HTTP = "http"
HTTPS = "https"

QUAY_FEDORA_CONTAINER_IMAGE = f"docker://{Images.Fedora.FEDORA_CONTAINER_IMAGE}"

TEST_FILE_NAME = "test-file.txt"
TEST_FILE_CONTENT = "test-content"

NUM_HOTPLUG_DISKS = 3
BLANK_DV_SIZE = "1Gi"

STORAGE_CLASS_A = "storage_class_a"
STORAGE_CLASS_B = "storage_class_b"

NO_STORAGE_CLASS_FAILURE_MESSAGE = (
    f"Test failed: {'{storage_class}'} storage class is not deployed. "
    f"Available storage classes: {'{cluster_storage_classes_names}'}. "
    "Ensure the correct storage_class is set in the global_config, "
    "or override it with the pytest params: "
    f"--tc={STORAGE_CLASS_A}:<storage_class_name> "
    f"--tc={STORAGE_CLASS_B}:<storage_class_name>"
)

DATA_IMPORT_CRON_IMAGE_STREAM_DOCKER_REF_ANNOTATION = "cdi.kubevirt.io/storage.import.imageStreamDockerRef"

RHEL8_STR = "rhel8"
RHEL8_IMAGE_STREAM = f"{RHEL8_STR}-image-stream"
# Login Red Hat Registry using the Customer Portal credentials,
# and get the rhel8 digest from oc image info registry.redhat.io/rhel8/rhel-guest-image:8.4.0-423
RHEL8_DIGEST = "947541648d7f12fd56d2224d55ce708d369f76ffeb4938c8846b287197f30970"
