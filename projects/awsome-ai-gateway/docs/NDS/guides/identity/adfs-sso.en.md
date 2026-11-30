# Configure Cognito SAML federation with ADFS

[한국어](adfs-sso.md) · **English** · [NDS documentation](../../README.en.md)

Collect the ADFS federation metadata URL or XML, exact group claim URI, group prefix, and administrator group. Coordinate both values of the Relying Party Trust:

| Field | Value |
|---|---|
| RP Identifier | `urn:amazon:cognito:sp:<user-pool-id>` |
| ACS URL | `https://<hosted-ui-host>/saml2/idpresponse` |

The setup tool prints the environment-specific values and writes the provider and group configuration to `gateway.yaml`.

```bash
python3 deployment/scripts/setup-adfs-sso.py setup \
  --provider-name ssir-adfs \
  --metadata-url https://adfs.example.com/federationmetadata/2007-06/federationmetadata.xml \
  --group-prefix ssir_ --admin-group ssir_claude_admin
```

Use `--metadata-file` when the metadata is supplied as a local XML file. Match the source claim explicitly if the IdP uses a different URI. Review and adopt any existing provider before applying, then run `./deploy render`, `./deploy apply --plan` and `./deploy doctor` around the approved change.

Use unqualified ADFS group names. To deliver multiple groups to the current Gateway parser, send the applicable groups in a semicolon-separated string within Cognito's 2,048-character limit. The SSIR configuration below uses a single group per sign-in. Group mapping requires mutable `custom:groups` and app-client **WriteAttributes** to populate it, plus **ReadAttributes** to expose it in the token. The repository Terraform module currently lists `custom:groups` in read attributes. Review deployed and declared settings and protect the role-bearing attribute from end-user changes. [AWS attribute mapping reference](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-specifying-attribute-mapping.html)

Verify the hosted sign-in button, a federated user's first login and group claim, their gateway team and role, a separate CLI login, and the native emergency account. [Group mapping and provisioning](ad-sync.en.md)

## SSIR team and role mapping from a single group

AD FS sign-in through Cognito succeeded. In the captured assertion, `temp` contained both SSIR groups. The mapped group claim, `http://schemas.sec.com/2018/05/identity/claims/DM`, contained only `SSIR_Claude_Admin`. Cognito stored that one value in `custom:groups`. SSIR chose to derive the team and role from a single group value.

| Group stored by Cognito | Gateway team | Group-derived role |
|---|---|---|
| `SSIR_Claude_Admin` | `Claude / Users` | `ADMIN` |
| `SSIR_Claude_Users` | `Claude / Users` | `DEVELOPER` |

Set the following in the NDS EKS deployment's `gateway.yaml` and include `SSIR_Claude_Admin` in the existing `oidc.admin_groups` list. Sign-in and Cognito sync use the alias for team selection. The original group determines the role.

```yaml
oidc:
  groups_claim: custom:groups
  group_prefix: SSIR_
  team_group_aliases:
    SSIR_Claude_Admin: SSIR_Claude_Users
```

Additional teams map directly from their group names. For example, `SSIR_Claude_Platform` maps to `Claude / Platform` and `SSIR_Claude_Data` to `Claude / Data`. A Gateway account belongs to one team. Assigning administrators to different teams requires a team-specific group or attribute. Use `TEAM_LEADER` for team management permissions.

After deploying to dev, run `gateway-cli login` separately with an Admin-only and a Users-only account. Confirm Virtual Key issuance, then make a short Claude CLI request with a model the Users team allows. Confirm both accounts' team assignments and roles in the dashboard.

## Staged rollout and AICM

Cognito remains the issuer in every stage. The stages differ in the **single authorization authority** used for groups and roles:

| Stage | Authentication | Group/role authority | AICM |
|---|---|---|---|
| 1 | Cognito native | Cognito pool groups (`cognito:groups`) | off |
| 2 | ADFS SAML through Cognito | optionally SAML attribute `custom:groups` | off |
| 3 | ADFS SAML through Cognito | Cognito pool groups (`cognito:groups`) | optional on |

Do not union the attribute and pool-group authorities. The implementation reads one configured claim at login, and unioning them makes removal timing ambiguous: a stale value in the other source can retain access after the intended authority has removed it. In stage 3, stale `custom:groups` values are not read by login or sync and therefore do not re-grant authorization. Cleaning up the no-longer-used mapping and the stale role-bearing attribute is still good hygiene, but it is a reviewed, narrowly scoped change — not a blanket deletion of every custom attribute (email, name, and attributes used by other applications must not be removed).

`infra.cognito_saml` plus a successful doctor check is provisioned-configuration evidence, not proof of a real login. Before opting in to AICM, complete a real ADFS test login in stage 2, verify token claims, team, and role, and test both the break-glass native administrator and existing `gateway-cli login`/Virtual Keys. `features.aicm_adfs_provider` and `COGNITO_FEDERATED_PROVIDER_NAME` select the SAML provider only; they do **not** perform Cognito account linking, merge user profiles, or migrate duplicate native/federated identities. Identify and handle duplicates operationally before cutover.

Before moving from stage 2 to 3, use EKS with internal administrator ingress (`network.admin_internal` or `network.mode=private`); the initial implementation is EKS-only and public `dev` remains off by policy. Confirm the exact provider key and client, the prepared pool-group membership, emergency access, existing credentials, and token/Virtual Key policies. Then set `features.aicm_adfs_provider: <provider-key>`. Rendering derives `AICM_API_ENABLED` and `COGNITO_FEDERATED_PROVIDER_NAME`; when off it explicitly renders `false` and an empty provider so stale lower-layer values are cleared. After cutover, verify that pool-group addition and removal grant and revoke access as expected before retiring the stage-2 attribute path.

For rollback from stage 3 to 2, turn AICM off before removing ADFS or changing authority, verify scoped access is closed, then restore and test the stage-2 group mapping. An existing AICM-scoped `svc-` token remains unusable while the feature is off. If the feature is re-enabled, that token may become usable again when it has not expired or been revoked; when rollback must permanently invalidate credentials, a human administrator must revoke the required lineage with `DELETE /admin/service-tokens/{token_id}` and review remaining scoped tokens, scopes, and CIDRs before re-enable.

The setup helper is for stage 2. It refuses to mutate a stage-3 configuration, and teardown of the selected provider is refused without file mutation while that provider is selected for AICM. Capture does not infer this setting; follow its note and manually preserve/restore the same provider selector together with `infra.cognito_saml`.
