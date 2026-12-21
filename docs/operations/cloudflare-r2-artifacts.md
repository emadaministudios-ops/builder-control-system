# Cloudflare R2 artifact storage

BCS can optionally keep an immutable ZIP copy of each integrated project revision in a private Cloudflare R2 bucket. The archive is uploaded by the API before it is served to the remote QA agent. If R2 is configured but the upload fails, BCS returns HTTP 503 instead of treating the archive as safely persisted.

Create a private R2 bucket and an API token limited to Object Read & Write for that bucket. Configure these Render environment variables on the BCS API service:

- BCS_R2_ENDPOINT_URL: https://<ACCOUNT_ID>.r2.cloudflarestorage.com
- BCS_R2_BUCKET: the exact bucket name
- BCS_R2_ACCESS_KEY_ID: the S3 access key ID
- BCS_R2_SECRET_ACCESS_KEY: the S3 secret access key
- BCS_R2_REGION: auto (optional; defaults to auto)

Do not enable public bucket access. Keep the credentials only in Render's secret environment variables; do not commit them or paste them into chat. Once configured, /health reports artifact_storage: r2_ready.

Objects are written under integrations/<integration-id>/<commit-sha>.zip. The commit SHA makes each revision immutable and independently recoverable. The current integration download endpoint remains authenticated; R2 is used as private durable storage, not as a public download URL.

If these variables are absent, BCS continues to work without R2 and /health reports artifact_storage: not_configured. A partial configuration is rejected at startup.
