# Marketplace payment webhook contract

Until a provider-specific integration is selected, the trusted payment relay
must send `POST /api/v1/marketplace/payments/receive/` with a JSON body and an
`X-Beldium-Signature` header. The header value is `sha256=` followed by the
lowercase hex HMAC-SHA256 digest of the **exact request body bytes**. The HMAC
key is the independent `MARKETPLACE_PAYMENT_WEBHOOK_SECRET` setting. Keep the
key in the deployment secret store; do not send it to the browser or commit it.

The endpoint accepts no payment events when the secret is unset. Signed events
are deduplicated by `(provider, event_id)`. The `payment_reference` must be the
server-generated reference returned on the order. An authenticated user token
does not substitute for the signature.

Before connecting a real provider, adapt the verifier to that provider's
documented signing format and test it with its signed test events.
