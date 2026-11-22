# Issues for the other owner

One entry per problem found in a file the finder does not own (see AGENTS.md "Ownership").
Delete an entry in the PR that fixes it.

## For Praharsha

### docs/agents.md and agent code: FastMCP is `MCPServer` in mcp 2.x (from Y2)
- **Where:** docs/agents.md line 160 ("FastMCP publishes an output schema"), and every agent server you write.
- **What breaks:** `from mcp.server.fastmcp import FastMCP` raises `ModuleNotFoundError` on the installed
  mcp 2.3. Use `from mcp.server.mcpserver import MCPServer`, `server = MCPServer("coder", log_level="WARNING")`,
  `@server.tool()`, `server.run()`. See `servers/workspace_server.py` for a complete example.
- **Also:** raise `ToolError("message")` (`mcp.server.mcpserver.exceptions`) for errors the orchestrator
  should see. A plain exception reaches the caller only as "Error executing tool X", without the message.
- **Fix:** in docs/agents.md, change "FastMCP" to "MCPServer".
