// A .yaml import is its parsed data (the yaml plugin in vite.config.ts); src/config.ts gives it a type.
declare module "*.yaml" {
  const data: unknown;
  export default data;
}
