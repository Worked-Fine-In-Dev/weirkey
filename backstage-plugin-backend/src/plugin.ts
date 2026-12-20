import { coreServices, createBackendPlugin } from "@backstage/backend-plugin-api";
import { createWeirkeyHandler } from "./handler.ts";

/** Calls Weirkey for the Weirkey frontend plugin, as the signed-in user, at `/api/weirkey`. */
export const weirkeyPlugin = createBackendPlugin({
  pluginId: "weirkey",
  register(env) {
    env.registerInit({
      deps: {
        config: coreServices.rootConfig,
        httpAuth: coreServices.httpAuth,
        httpRouter: coreServices.httpRouter,
      },
      async init({ config, httpAuth, httpRouter }) {
        httpRouter.use(
          createWeirkeyHandler({
            httpAuth,
            baseUrl: config.getString("weirkey.baseUrl"),
            privateKey: config.getString("weirkey.privateKey"),
          }),
        );
      },
    });
  },
});
