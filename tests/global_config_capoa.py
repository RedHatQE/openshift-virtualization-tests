"""Global configuration for CAPoA clusters.

Loads the base settings from tests/global_config.py and selects kubevirt-csi
as the default storage class. The storage class matrix also includes HPP CSI
storage classes (hostpath-csi-basic, hostpath-csi-pvc-block), so CAPoA
clusters running this configuration must provide those HPP storage classes.
"""

from typing import TYPE_CHECKING

from ocp_resources.datavolume import DataVolume
from pytest_testconfig import load_python

from utilities.constants.storage import HPP_CAPABILITIES, StorageClassNames
from utilities.storage import HppCsiStorageClass

if TYPE_CHECKING:
    from typing import Any

global config
global_config = load_python(py_file="tests/global_config.py", encoding="utf-8")

storage_class_matrix = [
    {
        StorageClassNames.KUBEVIRT_CSI: {
            "volume_mode": DataVolume.VolumeMode.BLOCK,
            "access_mode": DataVolume.AccessMode.RWX,
            "snapshot": False,
            "online_resize": True,
            "wffc": False,
            "default": True,
            "data_import_cron_source_format": "pvc",
        }
    },
    {HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC: HPP_CAPABILITIES},
    {HppCsiStorageClass.Name.HOSTPATH_CSI_PVC_BLOCK: HPP_CAPABILITIES},
]

storage_class_a = HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC
storage_class_b = StorageClassNames.KUBEVIRT_CSI
default_storage_class = StorageClassNames.KUBEVIRT_CSI
default_volume_mode = DataVolume.VolumeMode.BLOCK
default_access_mode = DataVolume.AccessMode.RWX

for _dir in dir():
    if not config:
        config: dict[str, Any] = {}
    val = locals()[_dir]
    if type(val) not in [bool, list, dict, str]:
        continue

    if _dir in ["encoding", "py_file", "TYPE_CHECKING"]:
        continue

    config[_dir] = locals()[_dir]
