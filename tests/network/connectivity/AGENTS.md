<!-- coderabbit-ai-generated:v1 -->

# Network Connectivity Tests

## Linux Bridge VLAN Coverage

- When reviewing Jira requirement links in `test_linux_bridge.py`, check what the fixtures configure. The positive and negative VLAN tests exercise VLAN tagging in the NetworkAttachmentDefinition (NAD) bridge configuration. The test names alone do not establish guest interface VLAN coverage.
