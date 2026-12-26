// GET /api/metrics?range=30d  — cached, fixed-query view of the BayMesh AMP workspace.
//
// Env (Vercel project settings):
//   AMP_ENDPOINT   https://aps-workspaces.<region>.amazonaws.com/workspaces/ws-…/
//   AWS_ROLE_ARN   role this project assumes via Vercel OIDC (read-only on that workspace)
// Locally (pnpm dev) AWS_ROLE_ARN is unset and AWS_ACCESS_KEY_ID/… are used instead.
import { awsCredentialsProvider } from "@vercel/oidc-aws-credentials-provider";
import { AmpClient, memoizeCredentials, regionFromEndpoint, type CredentialProvider } from "../lib/amp.js";
import { handleMetrics } from "../lib/handler.js";

let client: AmpClient | undefined;

function credentials(region: string): CredentialProvider {
  const roleArn = process.env.AWS_ROLE_ARN;
  if (roleArn) {
    return memoizeCredentials(
      awsCredentialsProvider({
        roleArn,
        roleSessionName: "baymeshtrics",
        durationSeconds: 3600,
        clientConfig: { region },
      }),
    );
  }
  return async () => {
    const { AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN } = process.env;
    if (!AWS_ACCESS_KEY_ID || !AWS_SECRET_ACCESS_KEY) {
      throw new Error("no AWS_ROLE_ARN (Vercel) and no AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY (local)");
    }
    return { accessKeyId: AWS_ACCESS_KEY_ID, secretAccessKey: AWS_SECRET_ACCESS_KEY, sessionToken: AWS_SESSION_TOKEN };
  };
}

function amp(): AmpClient {
  if (!client) {
    const endpoint = process.env.AMP_ENDPOINT;
    if (!endpoint) throw new Error("AMP_ENDPOINT is not set");
    const region = regionFromEndpoint(endpoint);
    client = new AmpClient({ endpoint, region, credentials: credentials(region) });
  }
  return client;
}

export default {
  fetch(request: Request): Promise<Response> {
    // @vercel/oidc normally reads the token from the request context; this
    // fallback covers runtimes that only pass it as a header.
    const token = request.headers.get("x-vercel-oidc-token");
    if (token) process.env.VERCEL_OIDC_TOKEN = token; // keep the freshest token for STS refreshes
    return handleMetrics(request, { amp });
  },
};
