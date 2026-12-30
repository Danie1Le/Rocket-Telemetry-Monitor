// Links that open the Demo with a chosen Fault and speed: ?fault=drift&speed=4.
import { FAULT_BUTTONS, type FaultButton, type Live } from "./live";

/**
 * The Fault and speed a query string asks for, each undefined unless given exactly once with a
 * known value. Only those known values leave here, never the link's own text.
 */
export function parseLink(search: string): { fault?: FaultButton; speed?: Live["speed"] } {
  const params = new URLSearchParams(search);
  const only = (name: string) => (params.getAll(name).length === 1 ? params.get(name)! : "");
  return {
    fault: FAULT_BUTTONS.find((button) => button === only("fault")),
    speed: ([1, 4] as const).find((speed) => String(speed) === only("speed")),
  };
}
