"""Contract version of `ai_fallback` (a single integer, only goes up).

Bump it whenever a caller starts to depend on something new here (an argument, a function,
a routing rule), so a consumer that vendors a copy can tell whether it is older than needed.

History:
  1 - base package.
  2 - `complete(..., lean=...)`.
  3 - Claude API as the first route, before the Claude CLI subscription.
"""
VERSION = 3
