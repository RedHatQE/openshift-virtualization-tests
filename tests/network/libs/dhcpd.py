import logging
import uuid
from typing import Final

from timeout_sampler import retry

from libs.net.ip import random_ipv4_address
from libs.vm.vm import BaseVirtualMachine
from tests.network.libs.guest import vm_console_shell_output
from utilities.constants.timeouts import TIMEOUT_2MIN, TIMEOUT_5SEC

LOGGER = logging.getLogger(__name__)


DHCP_IP_SUBNET: Final[str] = str(random_ipv4_address(net_seed=3, host_address=0).ip).rpartition(".")[0]
DHCP_IP_RANGE_START: Final[str] = str(random_ipv4_address(net_seed=3, host_address=3).ip)
DHCP_IP_RANGE_END: Final[str] = str(random_ipv4_address(net_seed=3, host_address=10).ip)
UNIQUE_CLIENT_ID = f"dhcp-client-id-{uuid.uuid4().hex[:16]}"
DHCP_SERVICE_RESTART = "sudo systemctl restart dhcpd"
DHCP_SERVER_CONF_FILE = """
cat <<EOF >> /etc/dhcp/dhcpd.conf
default-lease-time 3600;
max-lease-time 7200;
authoritative;
subnet {DHCP_IP_SUBNET}.0 netmask 255.255.255.0 {{
  option subnet-mask 255.255.255.0;
  option routers {DHCP_IP_SUBNET}.1;
  option domain-name-servers {DHCP_IP_SUBNET}.1;

  pool {{
    range {DHCP_IP_RANGE_START} {DHCP_IP_RANGE_END};
    allow known-clients;
    deny  unknown-clients;
  }}
}}
host intended_client_vm {{
  hardware ethernet {CLIENT_MAC_ADDRESS};
  option dhcp-client-identifier "{UNIQUE_CLIENT_ID}";
}}
EOF
"""


@retry(wait_timeout=TIMEOUT_2MIN, sleep=TIMEOUT_5SEC, exceptions_dict={})
def verify_dhcpd_activated(vm: BaseVirtualMachine) -> bool:
    is_active = (
        vm_console_shell_output(
            vm=vm,
            command="sudo systemctl is-active dhcpd",
            return_code_validation=False,
        ).strip()
        == "active"
    )
    if is_active:
        LOGGER.info(f"VM {vm.name} dhcpd is active")
    return is_active
