# Clients, employee rollout, and managed policy

[한국어](clients.md) · **English** · [Comparison index](README.en.md)

Operators can select a rollout profile and environment. Developers can follow the credential cache, installer, and managed-setting boundaries. The employee guide contains platform-specific steps. [Employee setup](../guides/clients/client-setup.en.md)

## Windows, Linux, and macOS rollout and recovery

- **Before** — The baseline included the gateway CLI and container client examples.
- **Problem** — Manual installation and upgrades varied by OS, and removal could lose pre-existing user settings. Some Windows deployments also needed to work with restricted network access.
- **Solution** — Windows Inno Setup and optional offline wheels, Linux deb packaging, and platform-specific managed rollout guides standardize installation. Use site configuration and generated managed drop-ins. Verify the package version and restoration after install, reinstall, and removal.

Evidence `2bcdab15` · `d0a8e080` · [installer source](../../../installer)

## CLI sign-in, caches, and device credentials

- **Before** — The CLI and key helper performed baseline OIDC or STS sign-in and VK acquisition.
- **Problem** — A cache from the wrong issuer or admin URL, or a credential near expiry, could cause repeated 401s. Bearer or VK values in shared configuration could become visible to other users.
- **Solution** — The helper reuses cached VKs when issuer, admin URL, and remaining lifetime match. Refresh and error paths are hardened, and user secrets use restricted permissions and atomic replacement. OTEL credentials are passed in user-scoped settings. `./deploy client-values` generates employee rollout values. Check both credential and destination scope.

Evidence `1ca215d5` · `4961c7f3` · `cc4ffed1` · [VK helper](../../../gateway-cli/src/api_key_helper) · [helper tests](../../../gateway-cli/tests/unit/test_api_key_helper_main.py)

## Claude Code, Cowork, and Codex routing

- **Before** — The baseline included gateway CLI, Claude and Codex containers, and compatible request routes.
- **Problem** — Copying URL, alias, and policy from another app could select the wrong API shape or app group.
- **Solution** — Claude Code uses Anthropic-compatible routing. Cowork uses its HTTPS inference gateway and managed profile. Codex uses OpenAI-compatible `/v1` settings. Effective model access, defaults, budgets, and reporting follow app identification. For the first inference request, verify the app label and alias as well as the response.

Evidence `2bcdab15` · `d77db5a0` · `8ad2016f` · [client profiles](../../../gateway-clients) · [client admin guide (KO)](../guides/clients/client-admin.md) · [client admin guide (EN)](../guides/clients/client-admin.en.md)

## Managed Cowork rollout and settings preservation

- **Before** — The generic baseline CLI did not cover the desktop installer and profile lifecycle.
- **Problem** — Employee-managed inference-gateway and authentication settings could produce inconsistent connections and manual recovery.
- **Solution** — A Cowork installer and managed profiles support installation, removal, and restoring prior settings. The Windows and macOS guides cover environment setup and checks. Validate HTTPS, the effective managed profile, sign-in, and first use in that environment.

Evidence `a11b7073` · [Cowork installer](../../../cowork-installer) · [Cowork guides](../cowork/README.md)

## Dynamic Claude Code policy

- **Before** — Managed defaults primarily lived in installed settings.
- **Problem** — Central changes could diverge from the device until reinstall. Operators also needed to know which settings applied when policy delivery failed.
- **Solution** — The optional `policy-helper` retrieves `GET /v1/policy` with a VK and merges the returned fragment into local defaults. It includes macOS installation, verification, and rollback tools. Check helper presence, VK, server policy response, and resulting local settings in order.

Evidence `73f78dc5` · `0bf98c9f` · `3349c975` · [policy helper source](../../../policy-helper)
