"""Per-session chat MCP entry point.

Launches the agent-side chat tool server for a single session. Kept as a
distinct entry point so the per-session MCP command in the generated
``mcp.json`` stays stable even if the server module is reorganized. The
trace-link prefix and interrupt-file handling live in the server module,
configured from the per-session environment.
"""

from lib.chat.mcp_server import main

if __name__ == "__main__":
    main()
