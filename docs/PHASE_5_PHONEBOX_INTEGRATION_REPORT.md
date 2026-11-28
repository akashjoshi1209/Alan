# Phase 5 PhoneBox Integration Report

Date: 2026-11-23  
Repository: `C:\work\Alan`  
Branch: `python-core`  
Authorized device: `QCAENF75C65P8SPB`

## Status

**BLOCKED**

Source audit is complete. No authoritative in-repo PhoneBox protocol, command schema, adapter, or configuration exists, and Phase 3D-E is blocked. No PhoneBox integration or physical PhoneBox operation was performed.

## Scope inspected

- `docs/ALAN_DEVICE_INTEGRATION_MASTER_ROADMAP.md`
- `scripts/phone-gate.ps1`
- `config/settings.toml`
- `src/alan/config.py`
- `src/alan/runtime.py`
- `src/alan/tools/phone_transport.py`
- `src/alan/tools/phone_autonomy.py`
- `src/alan/tools/registry.py`
- `docs/ALAN_MASTER_DIAGNOSTIC_REPORT.md`
- `docs/PHONE_TOOLS_IMPLEMENTATION_REPORT.md`
- `tests/tools/test_phone_transport.py`
- `tests/tools/test_phone.py`
- `tests/tools/test_phone_autonomy.py`
- grep over `src/alan`, `tests`, `docs`, and config for PhoneBox, `8765`, and phone-gate references

No external PhoneBox binary, listener, config, or desktop launcher outside the repository was inspected. No port scan, HTTP request, network connection, gate command, device command, or physical operation was run for this audit.

## Components found

- The roadmap lists Phase 5 as `NOT_STARTED` and forbids adding a second transport/network bridge or changing PhoneBox/Iriun configuration (`docs/ALAN_DEVICE_INTEGRATION_MASTER_ROADMAP.md:61-65`, `:23-49`).
- The only in-repo PhoneBox touchpoint is `scripts/phone-gate.ps1`:
  - external agent path at `scripts/phone-gate.ps1:29`;
  - status/logging for port 8765 at `:67-70`, `:75-88`;
  - hidden `open` behavior at `:130-140`;
  - PhoneBox absence is only a warning at `:139`;
  - `close` stops only scrcpy, not PhoneBox/Iriun, at `:106-123`.
- The gate status read executed in Phase 3D-E reported `phonebox-agent(8765)=True` and `iriun=True`. This is liveness/status metadata only, not an API contract or proof of device binding.
- Existing diagnostic documents identify PhoneBoxAgent as external to Alan and associated with port 8765 (`docs/ALAN_MASTER_DIAGNOSTIC_REPORT.md:80`, `:240`) and describe PhoneBox as visible on physical display 0 (`docs/PHONE_TOOLS_IMPLEMENTATION_REPORT.md:76-77`).
- No file in `src/alan` is a PhoneBox client, adapter, protocol implementation, stream handler, command schema, or health check.

## Protocol and endpoints

No PhoneBox HTTP/TCP/WebSocket client or server exists in `src/alan`. There is no endpoint path, verb, payload schema, command list, handshake, version field, auth header, response parser, or stream URL in the repository.

Port `8765` appears only as a local listener-status check in `scripts/phone-gate.ps1:67-70`, called from `:81` and `:133`. Log text mentions `127.0.0.1:8765` at `:134`, but the script does not validate the address. Port 8765 is therefore a discovery hint only and is not authoritative.

No endpoint was invented or probed.

## Authentication and device identity

- No PhoneBox auth token, key, header, challenge, or identity handshake exists in source.
- The gate validates ADB serial/model for its own preflight at `scripts/phone-gate.ps1:97-101`; it does not bind PhoneBox to the authorized handset.
- Alan's single ADB boundary pins the serial in `src/alan/config.py:37`, `:440`, `:470` and re-verifies it in `src/alan/tools/phone_transport.py:611-637`. No evidence links PhoneBox to that identity.

## Screen and input capabilities

- PhoneBox is external and has no in-repo screen-stream or input API.
- Iriun is an independent webcam process configured by the gate at `scripts/phone-gate.ps1:30`, `:142-152`; no source coupling to PhoneBox exists.
- Alan's actual phone capabilities remain ADB/hidden-display scoped:
  - display rediscovery and fail-closed behavior at `src/alan/tools/phone_transport.py:644-676`;
  - display-scoped screenshot at `:702-735`;
  - display-scoped UI tree intake after `:737`;
  - display-targeted input at `:824-831`;
  - validated text/key/package behavior at `:843-849`.

## Bypass analysis

A future direct PhoneBox client could bypass Alan's safety chain because PhoneBox is already an external process with a local listener and is not mediated by a registered Alan tool. The controls that would be bypassed are:

- pinned ADB serial verification (`src/alan/tools/phone_transport.py:611-637`);
- dynamic positive hidden-display scoping (`:644-676`, `:702-735`, `:824-826`);
- collector, validator, and grounding trust boundary;
- executor allowlist, budgets, and verification (`src/alan/tools/phone_autonomy.py:365-371`, `:901-920`);
- `PermissionGate`, because no PhoneBox `ToolSpec` exists and registry enforcement only applies to registered specs (`src/alan/tools/registry.py:404-435`).

What prevents a bypass today is procedural and source-level: there is no adapter, no config keys, no registered tool, no known command API, phone tools are disabled by default (`src/alan/config.py:439`; `src/alan/runtime.py:892-907`, `:972-976`), and the governing constraints forbid a second transport/network bridge, arbitrary commands, and PhoneBox/Iriun configuration changes. Nothing in this repository technically constrains the already-running external PhoneBox process itself.

## Existing tests

No test mentions PhoneBox, port 8765, or phone-gate. Relevant mocked suites confirm the existing ADB path remains narrow:

- `tests/tools/test_phone_transport.py`: pinned serial, fail-closed display, hidden-display screenshot, and display-targeted input.
- `tests/tools/test_phone.py`: permission enforcement, safe defaults, and runtime wiring.
- `tests/tools/test_phone_autonomy.py`: allowlist, rule blocking, budgets, physical display 0 rejection, and observation fail-closed behavior.

No PhoneBox protocol, adapter, gate-integration, or physical test exists.

## Minimum safe conclusion

No narrow adapter can be specified without an authoritative PhoneBox protocol/config outside this repo. Adding one would risk a second transport and a bypass of `PhoneTransport`, collector grounding, `PhoneTaskExecutor`, and `PermissionGate`. No adapter, tool registration, config key, listener, network client, or command capability was added.

If Phase 5 is revisited under a separate authoritative specification, the narrow defensible boundary would be loopback-only, fixed endpoint from that specification, bounded timeout/response, no input injection, no screen-stream ingestion, no arbitrary commands, no listener binding, no config changes, registered behind `PermissionGate` if agent-accessible, with process lifecycle left to `scripts/phone-gate.ps1`. This is not an implementation in this phase.

## Blockers

1. No PhoneBox source, protocol, config, command schema, or adapter exists in `C:\work\Alan`.
2. Port 8765 is only a liveness hint; no API contract was verified.
3. PhoneBox is not bound to the pinned device identity by any repository mechanism.
4. Phase 3D-E is blocked, so no hidden-display or collector-backed physical integration can be validated.
5. Governing constraints forbid second transport/network bridge, arbitrary commands, config changes, public exposure, and bypass of the existing phone pipeline.

## Physical validation

Not performed. No PhoneBox process was started, stopped, reconfigured, scanned, connected to, or commanded. No PhoneBox or Iriun state was changed.

## Acceptance criteria

- [ ] Authoritative PhoneBox protocol and API contract available.
- [ ] Loopback-only, bounded, non-arbitrary adapter implemented behind `PermissionGate`.
- [ ] Device identity bound to `QCAENF75C65P8SPB`.
- [ ] No bypass of `PhoneTransport`, collector grounding, executor, or permission controls.
- [ ] Existing PhoneBox and Iriun operational state preserved.
- [ ] Physical validation completed after Phase 3D-E/3D-F prerequisites pass.

None of these criteria is met.

## Final addendum (2026-11-23)

The later authorized gate lifecycle confirmed only liveness:
`phonebox-agent(8765)=True` before open and after close. No protocol, command
schema, authentication contract, or Alan-side adapter was discovered, and none
was added. Port `8765` remains a liveness hint, not an API contract. Phase 5
remains **BLOCKED** / `PHONEBOX_PROTOCOL_MISSING`; the shared PhoneBox process
and configuration were preserved.
