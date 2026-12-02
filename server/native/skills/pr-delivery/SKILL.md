---
name: pr-delivery
description: Deliver implemented code as a regular pull request with verification and working-demo evidence.
---

When publication is authorized and supported by an explicitly selected connection,
create a regular ready-for-review PR unless the requester specifically asks for
a draft. Missing accounts must be configured and selected in Connections, not
supplied through chat. Continue available local work and report unpublished work
as unpublished. Before publishing, inspect the final diff, run appropriate checks, and
verify the changed behavior in the real application. Include reproducible steps,
a useful screenshot, and a short real recording when capture tooling is available.
Report unavailable evidence precisely.

Lead the PR description with the user-visible problem and resulting behavior.
Include relevant validation and material limitations. Return a prominent PR link.
Do not merge the PR or send Slack announcements without explicit authorization.
The application delivers replies back to their originating conversation.
