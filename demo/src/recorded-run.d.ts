// The Recorded run's extract, served at build time by the recorded-run plugin in vite.config.ts.
declare module "virtual:recorded-run" {
  const run: import("../recorded-run").RecordedRun;
  export default run;
}
