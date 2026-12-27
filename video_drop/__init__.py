"""Local Auto iPhone Uploader application."""

import os

# go-ios serves its tunnel list on this local port, and every ios.exe this app starts inherits it.
# Its own default (60105) sits in Windows' dynamic range, where Hyper-V and WSL reserve blocks at
# boot and the tunnel then cannot start; ports below 49152 are never reserved that way.
os.environ.setdefault("GO_IOS_AGENT_PORT", "28100")
TUNNEL_API_PORT = int(os.environ["GO_IOS_AGENT_PORT"])
