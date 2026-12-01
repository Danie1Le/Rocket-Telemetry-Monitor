# 2. The demo runs a TypeScript port of the simulator and rules

Status: accepted

The demo has to load in about 2 s from GitHub Pages, with no server, so the simulator and the rules run in the visitor's browser. We port them to TypeScript rather than run the Python in the browser through Pyodide, which would be exact but is a download of roughly 10 MB and takes several seconds to load. To keep the second copy honest, CI runs the Python rules over every scenario, saves the alerts they open as golden files, and fails if the TypeScript port opens different ones. The port reads the same `sensors.yaml`, `scenarios/` and JSON-schema contracts as the services.

The demo is demo-only, which departs from the shared live-demo brief's "real frontend with a demo flag": the project has no frontend. A real mode would put ingest's API key in the browser and need CORS on ingest, which is new attack surface for a system that normally runs locally. Throughput, latency and chaos numbers can't be honestly reproduced in a browser, so the demo shows them only as recorded runs replayed from `results/`, never as simulated figures.
