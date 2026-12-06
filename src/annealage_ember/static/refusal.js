/**
 * What a refused (403) request says. Dependency-free so any page module can
 * import it. A hosted page is marked by the server (`data-auth="hosted"` on
 * `<html>`); it holds no token and no terminal, so it is told only to sign in.
 */

export const hostedPage = () =>
  typeof document !== "undefined" && document.documentElement?.dataset?.auth === "hosted";

/** `hasToken`: whether this page was opened with a token (a link the server printed). */
export function refusedMessage(hasToken) {
  if (hostedPage()) return "Signed out. Sign in again.";
  return hasToken
    ? "This link is stale. Reopen the URL the server printed."
    : "Not signed in. Open the URL the server printed, or have your tailnet login allowed.";
}
