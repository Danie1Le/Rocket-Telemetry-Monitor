import { scenarios, sensors } from "./config";

// Placeholder: shows that the config was bundled at build time.
document.querySelector("#status")!.textContent =
  `Bundled ${Object.keys(sensors.sensorTypes).length} sensors and ${Object.keys(scenarios).length} scenarios.`;
