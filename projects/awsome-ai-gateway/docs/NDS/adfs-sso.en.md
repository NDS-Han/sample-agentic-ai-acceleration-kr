# Configure Cognito SAML federation with ADFS

[한국어](adfs-sso.md) · **English** · [NDS documentation](README.en.md)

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

Use unqualified ADFS group names. Select only gateway groups and send them as one semicolon-separated string. Group mapping requires mutable `custom:groups` and app-client **WriteAttributes** to populate it, plus **ReadAttributes** to expose it in the token. The repository Terraform module currently lists `custom:groups` in read attributes. Review deployed and declared settings and protect the role-bearing attribute from end-user changes. [AWS attribute mapping reference](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-specifying-attribute-mapping.html)

Verify the hosted sign-in button, a federated user's first login and group claim, their gateway team and role, a separate CLI login, and the native emergency account. [Group mapping and provisioning](ad-sync.en.md)

## Staged rollout and AICM

Cognito remains the issuer in every stage: (1) Cognito native with pool groups and AICM off, (2) ADFS SAML through Cognito with optional stage-2 `custom:groups` attribute authority and AICM off, then (3) ADFS with pool groups as authority and optional AICM. `infra.cognito_saml` plus a successful doctor check is provisioned-configuration evidence, not proof of a real login. Operations must still verify the selected provider on the intended pool/client and perform a real ADFS test login.

Before moving from stage 2 to 3, use EKS with internal administrator ingress (`network.admin_internal` or `network.mode=private`); the initial implementation is EKS-only and public `dev` remains off by policy. Confirm the exact provider key and client, a real test user and emergency access, duplicate/native-federated identity handling, group synchronization and removal of stale AD attribute residue, and token/Virtual Key policies. Then set `features.aicm_adfs_provider: <provider-key>`. Rendering derives `AICM_API_ENABLED` and `COGNITO_FEDERATED_PROVIDER_NAME`; when off it explicitly renders `false` and an empty provider so stale lower-layer values are cleared.

For rollback from stage 3 to 2, turn AICM off before removing ADFS or changing authority, verify scoped access is closed, then restore and test the stage-2 group mapping. The setup helper is for stage 2. It refuses to mutate a stage-3 configuration, and teardown of the selected provider is refused without file mutation while that provider is selected for AICM. Capture does not infer this setting; follow its note and manually preserve/restore the same provider selector together with `infra.cognito_saml`.
