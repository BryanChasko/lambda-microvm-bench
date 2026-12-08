// Runtime config. Deploy writes config.json next to index.html, so the same
// build artifact works in every account and region. No ids live in the bundle.
// Shape is documented in frontend/README.md.

export interface AppConfig {
  // Base URL of the HTTP API, no trailing slash. Example: https://api.example.invalid/prod
  apiEndpoint: string;
  // Hosted UI base URL of the Cognito user pool domain. Example: https://auth.example.invalid
  cognitoDomain: string;
  // Public app client id. A public client has no secret, so PKCE is required.
  cognitoClientId: string;
}

let cached: AppConfig | undefined;

export async function loadConfig(): Promise<AppConfig> {
  if (cached) return cached;

  // "./config.json" is relative, so the page works under a sub-path such as /bench/.
  const res = await fetch("./config.json", { cache: "no-store" });
  if (!res.ok) {
    throw new Error(
      `config.json not found (HTTP ${res.status}). deploy writes it.`,
    );
  }

  const json: Partial<AppConfig> = await res.json();
  for (const key of [
    "apiEndpoint",
    "cognitoDomain",
    "cognitoClientId",
  ] as const) {
    if (!json[key]) throw new Error(`config.json is missing ${key}`);
  }

  cached = {
    apiEndpoint: json.apiEndpoint!.replace(/\/$/, ""),
    cognitoDomain: json.cognitoDomain!.replace(/\/$/, ""),
    cognitoClientId: json.cognitoClientId!,
  };
  return cached;
}
