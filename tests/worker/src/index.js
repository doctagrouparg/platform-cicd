import { version } from "./version.js";

export default {
  fetch(request, env) {
    return Response.json({ version, environment: env.APP_ENV });
  },
};
