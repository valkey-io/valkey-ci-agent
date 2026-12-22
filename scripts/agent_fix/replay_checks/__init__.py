"""Build commands for the factory-owned replay scripts in this directory."""

BUILDS = {"cluster_join": "make -j2 -C src valkey-server valkey-cli"}
