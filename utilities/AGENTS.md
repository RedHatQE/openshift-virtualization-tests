<!-- coderabbit-ai-generated:v1 -->

# Utilities Review Guidance

## VM Login and SSH Startup

When reviewing changes to VM login configuration or the default VM SSH startup path in `utilities/virt.py`, trace VM-creating smoke tests even when they do not mention the configuration directly. `running_vm` checks SSH connectivity by default, and `vm.login_params` reads `os_login_param` from `py_config`, so tests using configured OS login credentials can be affected indirectly.
