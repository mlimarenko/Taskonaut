# Model tool calls

Keep `Authority.wrap_tool_execute` in `agent.py` as the sole caller of
`ToolCaller.call`. Change `RetryPolicy` or `ToolCaller.outcome`, not the call path.
Retry transient read-only errors; escalate cancellation, auth denial, workspace
loss and SDK usage/retry termination to the workflow. Return other errors as
`ToolFailed`. Verify changes in a Temporal turn with a failing read-only tool.
