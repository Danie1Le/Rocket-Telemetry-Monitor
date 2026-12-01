# 2. The demo runs a TypeScript port of the simulator and rules

Status: accepted

## Context

The demo has to load in about 2 s from GitHub Pages, with no server. The project has no web frontend, so there is no real mode to put behind a demo flag. A real mode would put ingest's API key in the browser and need CORS on ingest, which is new attack surface for a system that normally runs locally.

## Decision

The simulator and the rules run in the visitor's browser, as a TypeScript port of the Python ones. The port reads the same `sensors.yaml`, `scenarios/` and JSON-schema contracts as the services.

To keep the second copy honest, CI runs the Python rules over every scenario, saves the alert events they produce (opens and closes) as golden files, and fails if the TypeScript port produces different ones.

We don't run the Python in the browser through Pyodide. It would be exact, but it is a download of roughly 10 MB and takes several seconds to load.

## Consequences

- The demo has no real mode: it never talks to ingest.
- Throughput, latency and chaos numbers can't be honestly reproduced in a browser, so the demo shows them only as recorded runs replayed from `results/`, never as simulated figures.
- The rules exist twice, and the golden files are the only thing keeping the copies in step.
