"""The operator console: a local Web screen (Starlette on 127.0.0.1, opened in an Edge app window).

C1 only reads: the server, the GPU owner, jobs and tasks, the records and the projects. It calls
the functions in runtime and tasks directly and never imports the MCP server. Start it with
`pythonw -m qwen_local_harness.console --home <runtime folder>`.
"""
