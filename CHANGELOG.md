# Changelog

## 0.1.0 (unreleased)
- Skeleton: manifest v2 with `python_runtime: external`, six tools, three hooks, the
  `hermes max-messenger` CLI and a bundled skill. Tools report `not_set_up`, `setup_stale` or
  `sidecar_down`; sending is blocked by the `pre_tool_call` hook and refused by the tools.
- Passes `hermes plugins validate` and `hermes plugins doctor --ci` on Hermes 0.23.4.
