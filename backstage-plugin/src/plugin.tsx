import {
  ApiBlueprint,
  PageBlueprint,
  createFrontendPlugin,
  discoveryApiRef,
  fetchApiRef,
} from "@backstage/frontend-plugin-api";
import { WeirkeyClient, weirkeyApiRef } from "./api.ts";

export const weirkeyApi = ApiBlueprint.make({
  params: (defineParams) =>
    defineParams({
      api: weirkeyApiRef,
      deps: { discoveryApi: discoveryApiRef, fetchApi: fetchApiRef },
      factory: ({ discoveryApi, fetchApi }) => new WeirkeyClient({ discoveryApi, fetchApi }),
    }),
});

export const weirkeyPage = PageBlueprint.make({
  params: {
    path: "/weirkey",
    title: "Weirkey",
    loader: () => import("./WeirkeyPage.tsx").then((m) => <m.WeirkeyPage />),
  },
});

/** Ask for infrastructure access and see what waits for your approval, signed in as yourself. */
export default createFrontendPlugin({
  pluginId: "weirkey",
  title: "Weirkey",
  extensions: [weirkeyApi, weirkeyPage],
});
