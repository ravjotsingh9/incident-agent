# OpenSpec

This folder holds the requirements of the incident investigation agent. The layout follows [Fission-AI/OpenSpec](https://github.com/Fission-AI/OpenSpec).

## Layout

- `specs/<capability>/spec.md` describes the behavior the code has now.
- `changes/<name>/` holds one proposed change: `proposal.md`, `design.md`, `tasks.md`, and spec deltas under `specs/`. Create that folder when you start a change.
- When a change ships, merge its deltas into `specs/` and move the folder to `changes/archive/`.

The current baseline is [`specs/architecture/spec.md`](specs/architecture/spec.md). It records the architecture of this repository: alert intake, storage and the investigation queue, the worker loop, read-only tools, FreezeReplay replay, the policy and repairs, and the console and HTTP surfaces.

Keep each spec as observable behavior. Put implementation notes in the change `design.md`.

## Validate

Node.js 22.20 or later is required.

```bash
npm ci
OPENSPEC_TELEMETRY=0 npm run openspec:validate
```

CI runs the same command. A spec or change that fails strict validation fails the build.
